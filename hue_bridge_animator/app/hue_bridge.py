"""Local Philips Hue Bridge v1 REST client and autonomous rule-loop deployer."""

from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

DATA_DIR = Path(os.environ.get("HUE_ANIMATOR_DATA_DIR", "/data"))
CONFIG_PATH = DATA_DIR / "config.json"

FLAG_UNIQUE_ID = "ha-hue-animator-active-v1"
STEP_UNIQUE_ID = "ha-hue-animator-step-v1"
RULE_PREFIX = "HAA_"


@dataclass
class HueColor:
    """Represents a Hue color in v1 16-bit hue / 8-bit sat space."""

    name: str
    hue_deg: float
    sat_pct: float

    @property
    def hue_16(self) -> int:
        return round((self.hue_deg % 360.0) / 360.0 * 65535)

    @property
    def sat_8(self) -> int:
        return max(0, min(254, round(self.sat_pct / 100.0 * 254)))

    @property
    def is_red(self) -> bool:
        h = self.hue_deg % 360.0
        return h >= 325.0 or h < 25.0

    @property
    def is_blue(self) -> bool:
        h = self.hue_deg % 360.0
        return 195.0 <= h <= 265.0


def load_config() -> dict[str, Any]:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_config(cfg: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


class _HueListener(ServiceListener):
    def __init__(self) -> None:
        self.bridges: list[dict[str, str]] = []

    def add_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        info = zc.get_service_info(type_, name)
        if not info:
            return
        addresses = info.parsed_addresses()
        if addresses:
            self.bridges.append({"name": name.split(".")[0], "ip": addresses[0]})

    def remove_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        pass

    def update_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        pass


async def discover_bridges(timeout_s: float = 2.0) -> list[dict[str, str]]:
    """Discover local Hue Bridges via mDNS (_hue._tcp.local.) and meethue fallback."""
    found: dict[str, str] = {}
    zc = Zeroconf()
    listener = _HueListener()
    try:
        ServiceBrowser(zc, "_hue._tcp.local.", listener)
        import asyncio

        await asyncio.sleep(timeout_s)
        for item in listener.bridges:
            found[item["ip"]] = item["name"]
    finally:
        zc.close()

    if not found:
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get("https://discovery.meethue.com")
                if resp.status_code == 200:
                    for b in resp.json():
                        ip = b.get("internalipaddress")
                        if ip:
                            found[ip] = f"Hue Bridge ({b.get('id', ip)[-6:]})"
        except Exception:
            pass

    return [{"ip": ip, "name": name} for ip, name in found.items()]


def _client(bridge_ip: str) -> httpx.AsyncClient:
    # Hue Bridges use a local self-signed TLS cert on LAN.
    return httpx.AsyncClient(base_url=f"https://{bridge_ip}", verify=False, timeout=8.0)


async def pair_bridge(bridge_ip: str) -> str:
    """Create a local application key (requires link button pressed within 30s)."""
    async with _client(bridge_ip) as client:
        resp = await client.post("/api", json={"devicetype": "ha_hue_animator#ha"})
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list) and data:
            first = data[0]
            if "success" in first:
                return first["success"]["username"]
            if "error" in first:
                raise RuntimeError(first["error"].get("description", "Pairing failed"))
    raise RuntimeError("Unexpected response from Hue Bridge")


async def get_lights_and_rooms(bridge_ip: str, app_key: str) -> dict[str, Any]:
    async with _client(bridge_ip) as client:
        lights_r, groups_r, sensors_r, rules_r, scenes_r = (
            await client.get(f"/api/{app_key}/lights"),
            await client.get(f"/api/{app_key}/groups"),
            await client.get(f"/api/{app_key}/sensors"),
            await client.get(f"/api/{app_key}/rules"),
            await client.get(f"/api/{app_key}/scenes"),
        )
        for r in (lights_r, groups_r, sensors_r, rules_r, scenes_r):
            r.raise_for_status()

    lights_raw = lights_r.json()
    groups_raw = groups_r.json()
    sensors_raw = sensors_r.json()
    rules_raw = rules_r.json()
    scenes_raw = scenes_r.json()

    lights = [
        {
            "id": lid,
            "name": ldata.get("name", f"Light {lid}"),
            "reachable": ldata.get("state", {}).get("reachable", False),
            "on": ldata.get("state", {}).get("on", False),
            "colormode": ldata.get("state", {}).get("colormode"),
        }
        for lid, ldata in lights_raw.items()
        if "hue" in ldata.get("state", {}) or "xy" in ldata.get("state", {})
    ]
    lights.sort(key=lambda x: x["name"].lower())

    rooms = [
        {
            "id": gid,
            "name": gdata.get("name", f"Group {gid}"),
            "type": gdata.get("type", ""),
            "lights": gdata.get("lights", []),
        }
        for gid, gdata in groups_raw.items()
        if gdata.get("type") in ("Room", "Zone")
    ]
    rooms.sort(key=lambda x: x["name"].lower())

    flag_active = False
    for sdata in sensors_raw.values():
        if sdata.get("uniqueid") == FLAG_UNIQUE_ID:
            flag_active = bool(sdata.get("state", {}).get("flag", False))

    deployed_rules = sum(1 for r in rules_raw.values() if r.get("name", "").startswith(RULE_PREFIX))

    scenes = [
        {
            "id": sid,
            "name": sdata.get("name", sid),
            "group": sdata.get("group"),
            "lights": sdata.get("lights", []),
        }
        for sid, sdata in scenes_raw.items()
        if sdata.get("type") == "GroupScene"
    ]
    scenes.sort(key=lambda x: x["name"].lower())

    return {
        "lights": lights,
        "rooms": rooms,
        "scenes": scenes,
        "active": flag_active,
        "deployed_rules": deployed_rules,
    }


def _format_ddx(seconds: int) -> str:
    seconds = max(1, min(3599, seconds))
    mm, ss = divmod(seconds, 60)
    return f"PT00:{mm:02d}:{ss:02d}"


def build_non_matching_steps(
    light_ids: list[str],
    colors: list[HueColor],
    num_steps: int = 20,
    mode: str = "random",
    max_one_yellow: bool = False,
    max_one_green: bool = False,
    max_one_blue: bool = False,
) -> tuple[list[int], list[tuple[str, int, int]]]:
    """Generate initial color indices and a sequence of (light_id, prev_c, next_c) steps
    where adjacent bulbs never share the same color."""
    n_bulbs = len(light_ids)
    n_colors = len(colors)
    if n_bulbs == 0 or n_colors < 2:
        raise ValueError("Select at least 1 bulb and 2 colors.")
    if n_bulbs >= 2 and n_colors < 2:
        raise ValueError("Need at least 2 colors to avoid matching neighbors.")

    yellow_indices = {i for i, c in enumerate(colors) if 35.0 <= (c.hue_deg % 360.0) < 75.0}
    green_indices = {i for i, c in enumerate(colors) if 80.0 <= (c.hue_deg % 360.0) < 170.0}
    blue_indices = {i for i, c in enumerate(colors) if 195.0 <= (c.hue_deg % 360.0) <= 265.0}

    state = [i % n_colors for i in range(n_bulbs)]
    initial = list(state)
    steps: list[tuple[str, int, int]] = []

    if mode == "wave" and n_colors >= 3:
        # Update right-to-left so the wave shifts smoothly without neighbor collisions.
        for cycle in range(max(1, num_steps // n_bulbs)):
            offset = cycle + 1
            for b_idx in range(n_bulbs - 1, -1, -1):
                prev_c = state[b_idx]
                next_c = (b_idx + offset) % n_colors
                if next_c == prev_c:
                    next_c = (next_c + 1) % n_colors
                state[b_idx] = next_c
                steps.append((light_ids[b_idx], prev_c, next_c))
        return initial, steps

    def _valid_moves_for(st: list[int]) -> list[tuple[int, int]]:
        moves: list[tuple[int, int]] = []
        capped_mode = max_one_yellow or max_one_green or max_one_blue
        for bi in range(n_bulbs):
            if not capped_mode and n_bulbs > n_colors and st.count(st[bi]) < 2:
                continue
            cur_c = st[bi]
            for nc in range(n_colors):
                if nc == cur_c:
                    continue
                if bi > 0 and nc == st[bi - 1]:
                    continue
                if bi < n_bulbs - 1 and nc == st[bi + 1]:
                    continue
                nxt = list(st)
                nxt[bi] = nc
                if capped_mode:
                    if max_one_yellow and any(nxt.count(yi) > 1 for yi in yellow_indices):
                        continue
                    if max_one_green and any(nxt.count(gi) > 1 for gi in green_indices):
                        continue
                    if max_one_blue and any(nxt.count(bi_) > 1 for bi_ in blue_indices):
                        continue
                    if n_colors >= 4 and any(nxt.count(c) > 2 for c in range(n_colors)):
                        continue
                    if len(set(nxt)) < min(3, n_colors):
                        continue
                moves.append((bi, nc))
        return moves

    seen_per_bulb: list[set[int]] = [{state[i]} for i in range(n_bulbs)]
    prev_color_per_bulb: list[int] = [-1] * n_bulbs
    last_bulb = -1
    capped_mode = max_one_yellow or max_one_green or max_one_blue
    for _ in range(num_steps):
        all_moves = _valid_moves_for(state)
        safe_moves = []
        for bi, nc in all_moves:
            nxt = list(state)
            nxt[bi] = nc
            if _valid_moves_for(nxt):
                safe_moves.append((bi, nc))
        if safe_moves:
            all_moves = safe_moves

        if max_one_yellow and yellow_indices and all(state.count(yi) == 0 for yi in yellow_indices):
            ymoves = [(bi, nc) for bi, nc in all_moves if nc in yellow_indices]
            if ymoves:
                all_moves = ymoves
        elif max_one_green and green_indices and all(state.count(gi) == 0 for gi in green_indices):
            gmoves = [(bi, nc) for bi, nc in all_moves if nc in green_indices]
            if gmoves:
                all_moves = gmoves
        elif max_one_blue and blue_indices and all(state.count(bi_) == 0 for bi_ in blue_indices):
            bmoves = [(bi, nc) for bi, nc in all_moves if nc in blue_indices]
            if bmoves:
                all_moves = bmoves

        # Encourage each bulb to visit all colors evenly and avoid A -> B -> A bouncing.
        no_bounce = [(bi, nc) for bi, nc in all_moves if nc != prev_color_per_bulb[bi]]
        if no_bounce:
            all_moves = no_bounce

        unvisited_moves = [(bi, nc) for bi, nc in all_moves if nc not in seen_per_bulb[bi]]
        if unvisited_moves:
            all_moves = unvisited_moves

        non_repeat = [(bi, nc) for bi, nc in all_moves if bi != last_bulb]
        if non_repeat:
            all_moves = non_repeat

        if not all_moves:
            break
        b_idx, next_c = random.choice(all_moves)
        cur_c = state[b_idx]
        last_bulb = b_idx
        prev_color_per_bulb[b_idx] = cur_c
        state[b_idx] = next_c
        seen_per_bulb[b_idx].add(next_c)
        if len(seen_per_bulb[b_idx]) == n_colors:
            seen_per_bulb[b_idx] = {next_c}
        steps.append((light_ids[b_idx], cur_c, next_c))

    # Close the cycle back to `initial` via BFS so wrap-around preserves all invariants.
    if (n_bulbs > n_colors or capped_mode) and tuple(state) != tuple(initial):
        from collections import deque

        start_t = tuple(state)
        goal_t = tuple(initial)
        q: deque[tuple[tuple[int, ...], list[tuple[int, int, int]]]] = deque([(start_t, [])])
        visited = {start_t}
        closing_path: list[tuple[int, int, int]] | None = None

        while q:
            cur_t, path = q.popleft()
            if cur_t == goal_t:
                closing_path = path
                break
            if len(path) >= 12:
                continue
            for bi in range(n_bulbs):
                if not capped_mode and cur_t.count(cur_t[bi]) < 2:
                    continue
                for nc in range(n_colors):
                    if nc == cur_t[bi]:
                        continue
                    if bi > 0 and nc == cur_t[bi - 1]:
                        continue
                    if bi < n_bulbs - 1 and nc == cur_t[bi + 1]:
                        continue
                    nxt = list(cur_t)
                    nxt[bi] = nc
                    if capped_mode:
                        if max_one_yellow and any(nxt.count(yi) > 1 for yi in yellow_indices):
                            continue
                        if max_one_green and any(nxt.count(gi) > 1 for gi in green_indices):
                            continue
                        if max_one_blue and any(nxt.count(bi_) > 1 for bi_ in blue_indices):
                            continue
                        if n_colors >= 4 and any(nxt.count(c) > 2 for c in range(n_colors)):
                            continue
                        if len(set(nxt)) < min(3, n_colors):
                            continue
                    nxt_t = tuple(nxt)
                    if nxt_t not in visited:
                        visited.add(nxt_t)
                        q.append((nxt_t, path + [(bi, cur_t[bi], nc)]))

        if closing_path:
            for bi, prev_c, nc in closing_path:
                steps.append((light_ids[bi], prev_c, nc))

    return initial, steps


async def _find_or_create_sensors(client: httpx.AsyncClient, app_key: str) -> tuple[str, str]:
    sensors = (await client.get(f"/api/{app_key}/sensors")).json()
    flag_id: str | None = None
    step_id: str | None = None
    for sid, sdata in sensors.items():
        uid = sdata.get("uniqueid")
        if uid == FLAG_UNIQUE_ID:
            flag_id = sid
        elif uid == STEP_UNIQUE_ID:
            step_id = sid

    if not flag_id:
        res = (
            await client.post(
                f"/api/{app_key}/sensors",
                json={
                    "name": "HA Hue Animator Active",
                    "modelid": "PHA_FLAG",
                    "swversion": "1.0",
                    "type": "CLIPGenericFlag",
                    "uniqueid": FLAG_UNIQUE_ID,
                    "manufacturername": "HAApps",
                },
            )
        ).json()
        flag_id = res[0]["success"]["id"]

    if not step_id:
        res = (
            await client.post(
                f"/api/{app_key}/sensors",
                json={
                    "name": "HA Hue Animator Step",
                    "modelid": "PHA_STATUS",
                    "swversion": "1.0",
                    "type": "CLIPGenericStatus",
                    "uniqueid": STEP_UNIQUE_ID,
                    "manufacturername": "HAApps",
                },
            )
        ).json()
        step_id = res[0]["success"]["id"]

    return str(flag_id), str(step_id)


async def clear_animator_rules(bridge_ip: str, app_key: str) -> int:
    deleted = 0
    async with _client(bridge_ip) as client:
        rules = (await client.get(f"/api/{app_key}/rules")).json()
        for rid, rdata in rules.items():
            if rdata.get("name", "").startswith(RULE_PREFIX):
                await client.delete(f"/api/{app_key}/rules/{rid}")
                deleted += 1
        sensors = (await client.get(f"/api/{app_key}/sensors")).json()
        for sid, sdata in sensors.items():
            if sdata.get("uniqueid") == FLAG_UNIQUE_ID:
                await client.put(f"/api/{app_key}/sensors/{sid}/state", json={"flag": False})
    return deleted


async def set_animator_active(bridge_ip: str, app_key: str, active: bool) -> None:
    async with _client(bridge_ip) as client:
        flag_id, step_id = await _find_or_create_sensors(client, app_key)
        await client.put(f"/api/{app_key}/sensors/{flag_id}/state", json={"flag": active})
        if active:
            await client.put(f"/api/{app_key}/sensors/{step_id}/state", json={"status": 0})


def _hsv_to_xy(hue_deg: float, sat_pct: float) -> dict[str, float]:
    """Convert HSV (v=1.0) to CIE 1931 xy for Hue CLIP v2."""
    import colorsys

    r, g, b = colorsys.hsv_to_rgb((hue_deg % 360.0) / 360.0, max(0.0, min(1.0, sat_pct / 100.0)), 1.0)

    def _lin(c: float) -> float:
        return ((c + 0.055) / 1.055) ** 2.4 if c > 0.04045 else c / 12.92

    rl, gl, bl = _lin(r), _lin(g), _lin(b)
    x_val = rl * 0.664511 + gl * 0.154324 + bl * 0.162028
    y_val = rl * 0.283881 + gl * 0.668433 + bl * 0.047685
    z_val = rl * 0.000088 + gl * 0.072310 + bl * 0.986039
    total = x_val + y_val + z_val
    if total == 0:
        return {"x": 0.3127, "y": 0.3290}
    return {"x": round(x_val / total, 4), "y": round(y_val / total, 4)}


async def apply_v2_effect(
    bridge_ip: str,
    app_key: str,
    light_ids: list[str],
    effect: str,
    color: HueColor | None = None,
    speed: float = 0.5,
    xy: list[float] | None = None,
) -> dict[str, Any]:
    """Send Hue CLIP v2 effects_v2 (effect + optional color & speed) to selected v1 light IDs."""
    headers = {"hue-application-key": app_key}
    async with _client(bridge_ip) as client:
        v2_resp = await client.get("/clip/v2/resource/light", headers=headers)
        v2_resp.raise_for_status()
        v2_lights = v2_resp.json().get("data", [])

        v1_to_v2: dict[str, dict[str, Any]] = {}
        for item in v2_lights:
            id_v1 = item.get("id_v1", "")
            if id_v1.startswith("/lights/"):
                v1_to_v2[id_v1.split("/")[-1]] = item

        updated: list[str] = []
        skipped: list[dict[str, str]] = []
        speed_clamped = max(0.0, min(1.0, float(speed)))

        for lid in light_ids:
            v2_item = v1_to_v2.get(lid)
            if not v2_item:
                skipped.append({"id": lid, "reason": "Not found in CLIP v2"})
                continue

            supported = v2_item.get("effects_v2", {}).get("status", {}).get("effect_values", [])
            if effect != "no_effect" and supported and effect not in supported:
                skipped.append({"id": lid, "reason": f"Does not support '{effect}'"})
                continue

            action: dict[str, Any] = {"effect": effect}
            if effect != "no_effect":
                params: dict[str, Any] = {"speed": speed_clamped}
                if xy is not None and len(xy) == 2:
                    params["color"] = {"xy": {"x": float(xy[0]), "y": float(xy[1])}}
                elif color is not None:
                    params["color"] = {"xy": _hsv_to_xy(color.hue_deg, color.sat_pct)}
                action["parameters"] = params

            payload = {"on": {"on": True}, "effects_v2": {"action": action}}
            put_resp = await client.put(
                f"/clip/v2/resource/light/{v2_item['id']}",
                headers=headers,
                json=payload,
            )
            put_resp.raise_for_status()
            updated.append(lid)

    return {"updated": updated, "skipped": skipped, "effect": effect, "speed": speed_clamped}


async def deploy_animation_to_bridge(
    bridge_ip: str,
    app_key: str,
    light_ids: list[str],
    colors: list[HueColor],
    interval_seconds: int = 7,
    min_interval_seconds: int | None = None,
    max_interval_seconds: int | None = None,
    fade_seconds: float = 1.0,
    snap_red_blue: bool = True,
    num_steps: int = 20,
    mode: str = "random",
    scene_map: dict[str, dict[str, str]] | None = None,
    max_one_yellow: bool = False,
    max_one_green: bool = False,
    max_one_blue: bool = False,
) -> dict[str, Any]:
    """Write autonomous timer rules and step sensors onto the local Hue Bridge."""
    initial, steps = build_non_matching_steps(
        light_ids=light_ids,
        colors=colors,
        num_steps=num_steps,
        mode=mode,
        max_one_yellow=max_one_yellow,
        max_one_green=max_one_green,
        max_one_blue=max_one_blue,
    )
    lo = min_interval_seconds if min_interval_seconds is not None else interval_seconds
    hi = max_interval_seconds if max_interval_seconds is not None else interval_seconds
    if lo > hi:
        lo, hi = hi, lo
    default_trans = max(0, round(fade_seconds * 10))
    scene_map = scene_map or {}

    await clear_animator_rules(bridge_ip, app_key)

    async with _client(bridge_ip) as client:
        flag_id, step_id = await _find_or_create_sensors(client, app_key)
        scenes_raw = (await client.get(f"/api/{app_key}/scenes")).json()

        def _scene_action(lid: str, col_name: str) -> dict[str, Any] | None:
            sid = (scene_map.get(lid) or {}).get(col_name)
            if not sid or sid not in scenes_raw:
                return None
            gid = scenes_raw[sid].get("group") or "0"
            return {"address": f"/groups/{gid}/action", "method": "PUT", "body": {"scene": sid}}

        # Apply initial non-matching colors (or mapped scenes) to all selected bulbs.
        for b_idx, c_idx in enumerate(initial):
            lid = light_ids[b_idx]
            col = colors[c_idx]
            sc_act = _scene_action(lid, col.name)
            if sc_act:
                await client.put(f"/api/{app_key}{sc_act['address']}", json=sc_act["body"])
            else:
                xy = _hsv_to_xy(col.hue_deg, col.sat_pct)
                await client.put(
                    f"/api/{app_key}/lights/{lid}/state",
                    json={
                        "on": True,
                        "xy": [xy["x"], xy["y"]],
                        "effect": "none",
                        "transitiontime": 0,
                    },
                )

        total = len(steps)
        created_rules = 0
        for k, (lid, prev_c_idx, next_c_idx) in enumerate(steps):
            prev_col = colors[prev_c_idx]
            next_col = colors[next_c_idx]
            is_red_blue = (prev_col.is_red and next_col.is_blue) or (
                prev_col.is_blue and next_col.is_red
            )
            trans = 0 if (snap_red_blue and is_red_blue) else default_trans

            sc_act = _scene_action(lid, next_col.name)
            if sc_act:
                light_action = sc_act
            else:
                next_xy = _hsv_to_xy(next_col.hue_deg, next_col.sat_pct)
                light_action = {
                    "address": f"/lights/{lid}/state",
                    "method": "PUT",
                    "body": {
                        "xy": [next_xy["x"], next_xy["y"]],
                        "effect": "none",
                        "transitiontime": trans,
                    },
                }

            step_ddx = _format_ddx(random.randint(lo, hi))
            rule_body = {
                "name": f"{RULE_PREFIX}Step_{k}",
                "conditions": [
                    {"address": f"/sensors/{flag_id}/state/flag", "operator": "eq", "value": "true"},
                    {"address": f"/sensors/{step_id}/state/status", "operator": "eq", "value": str(k)},
                    {
                        "address": f"/sensors/{step_id}/state/lastupdated",
                        "operator": "ddx",
                        "value": step_ddx,
                    },
                ],
                "actions": [
                    light_action,
                    {
                        "address": f"/sensors/{step_id}/state",
                        "method": "PUT",
                        "body": {"status": (k + 1) % total},
                    },
                ],
            }
            resp = await client.post(f"/api/{app_key}/rules", json=rule_body)
            resp.raise_for_status()
            res_json = resp.json()
            if isinstance(res_json, list) and res_json and "error" in res_json[0]:
                raise RuntimeError(res_json[0]["error"].get("description", "Rule creation failed"))
            created_rules += 1

        await client.put(f"/api/{app_key}/sensors/{flag_id}/state", json={"flag": True})
        await client.put(f"/api/{app_key}/sensors/{step_id}/state", json={"status": 0})

    return {
        "flag_sensor_id": flag_id,
        "step_sensor_id": step_id,
        "rules_created": created_rules,
        "interval_seconds": interval_seconds,
        "min_interval_seconds": lo,
        "max_interval_seconds": hi,
    }
