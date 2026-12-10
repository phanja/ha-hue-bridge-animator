"""FastAPI backend for the Hue Bridge Animator Home Assistant App."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.hue_bridge import (
    HueColor,
    apply_v2_effect,
    clear_animator_rules,
    deploy_animation_to_bridge,
    discover_bridges,
    get_lights_and_rooms,
    load_config,
    pair_bridge,
    save_config,
    set_animator_active,
)

STATIC_DIR = Path(__file__).parent / "static"


async def _stdin_listener() -> None:
    """Listen for commands from Home Assistant's hassio.app_stdin service."""
    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            await asyncio.sleep(1.0)
            continue
        raw = line.strip()
        if not raw:
            continue
        cfg = load_config()
        bridge_ip = cfg.get("bridge_ip")
        app_key = cfg.get("app_key")
        if not bridge_ip or not app_key:
            continue

        active: bool | None = None
        effect_cmd: dict[str, Any] | None = None
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and "effect" in parsed:
                effect_cmd = parsed
            elif isinstance(parsed, dict) and "active" in parsed:
                active = bool(parsed["active"])
            elif isinstance(parsed, str):
                active = parsed.lower() in ("start", "on", "true", "resume")
            elif isinstance(parsed, bool):
                active = parsed
        except Exception:
            active = raw.lower() in ("start", "on", "true", "resume")

        if effect_cmd is not None:
            lids = effect_cmd.get("light_ids") or (
                [str(effect_cmd["light_id"])] if "light_id" in effect_cmd else []
            )
            if lids:
                try:
                    await apply_v2_effect(
                        bridge_ip=bridge_ip,
                        app_key=app_key,
                        light_ids=[str(x) for x in lids],
                        effect=str(effect_cmd["effect"]),
                        speed=float(effect_cmd.get("speed", 0.5)),
                        xy=effect_cmd.get("xy"),
                    )
                except Exception as exc:
                    print(f"[stdin] Failed to apply effect: {exc}", flush=True)
            continue

        if active is not None:
            try:
                await set_animator_active(bridge_ip, app_key, active)
            except Exception as exc:
                print(f"[stdin] Failed to set active={active}: {exc}", flush=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_stdin_listener())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="Hue Bridge Animator", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class PairRequest(BaseModel):
    bridge_ip: str = Field(..., min_length=7)


class ColorInput(BaseModel):
    name: str
    hue_deg: float
    sat_pct: float = 90.0


class DeployRequest(BaseModel):
    light_ids: list[str]
    colors: list[ColorInput]
    interval_seconds: int = Field(default=7, ge=1, le=300)
    min_interval_seconds: int | None = Field(default=None, ge=1, le=300)
    max_interval_seconds: int | None = Field(default=None, ge=1, le=300)
    fade_seconds: float = Field(default=1.0, ge=0.0, le=10.0)
    snap_red_blue: bool = True
    num_steps: int = Field(default=20, ge=4, le=120)
    mode: str = Field(default="random")
    scene_map: dict[str, dict[str, str]] = Field(default_factory=dict)
    avoid_yellow_green: bool = False
    avoid_yellow_green_lights: list[str] = Field(default_factory=list)
    max_one_yellow: bool = False


class ToggleRequest(BaseModel):
    active: bool


class EffectRequest(BaseModel):
    light_ids: list[str]
    effect: str
    color: ColorInput | None = None
    speed: float = Field(default=0.5, ge=0.0, le=1.0)


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@app.get("/api/status")
async def api_status() -> dict[str, Any]:
    cfg = load_config()
    bridge_ip = cfg.get("bridge_ip")
    app_key = cfg.get("app_key")
    if not bridge_ip or not app_key:
        return {"paired": False, "bridge_ip": bridge_ip}

    try:
        info = await get_lights_and_rooms(bridge_ip, app_key)
        return {
            "paired": True,
            "bridge_ip": bridge_ip,
            "last_deploy": cfg.get("last_deploy"),
            **info,
        }
    except Exception as exc:
        return {"paired": True, "bridge_ip": bridge_ip, "error": str(exc)}


@app.get("/api/discover")
async def api_discover() -> dict[str, Any]:
    bridges = await discover_bridges()
    return {"bridges": bridges}


@app.post("/api/pair")
async def api_pair(req: PairRequest) -> dict[str, Any]:
    try:
        app_key = await pair_bridge(req.bridge_ip.strip())
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    cfg = load_config()
    cfg["bridge_ip"] = req.bridge_ip.strip()
    cfg["app_key"] = app_key
    save_config(cfg)
    return {"paired": True, "bridge_ip": cfg["bridge_ip"]}


@app.post("/api/deploy")
async def api_deploy(req: DeployRequest) -> dict[str, Any]:
    cfg = load_config()
    bridge_ip = cfg.get("bridge_ip")
    app_key = cfg.get("app_key")
    if not bridge_ip or not app_key:
        raise HTTPException(status_code=400, detail="Bridge not paired yet.")

    colors = [HueColor(name=c.name, hue_deg=c.hue_deg, sat_pct=c.sat_pct) for c in req.colors]
    try:
        result = await deploy_animation_to_bridge(
            bridge_ip=bridge_ip,
            app_key=app_key,
            light_ids=req.light_ids,
            colors=colors,
            interval_seconds=req.interval_seconds,
            min_interval_seconds=req.min_interval_seconds,
            max_interval_seconds=req.max_interval_seconds,
            fade_seconds=req.fade_seconds,
            snap_red_blue=req.snap_red_blue,
            num_steps=req.num_steps,
            mode=req.mode,
            scene_map=req.scene_map,
            avoid_yellow_green=req.avoid_yellow_green,
            avoid_yellow_green_lights=req.avoid_yellow_green_lights,
            max_one_yellow=req.max_one_yellow,
        )
        cfg["last_deploy"] = req.model_dump()
        save_config(cfg)
        return {"ok": True, **result}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/toggle")
async def api_toggle(req: ToggleRequest) -> dict[str, Any]:
    cfg = load_config()
    bridge_ip = cfg.get("bridge_ip")
    app_key = cfg.get("app_key")
    if not bridge_ip or not app_key:
        raise HTTPException(status_code=400, detail="Bridge not paired yet.")
    try:
        await set_animator_active(bridge_ip, app_key, req.active)
        return {"ok": True, "active": req.active}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/clear")
async def api_clear() -> dict[str, Any]:
    cfg = load_config()
    bridge_ip = cfg.get("bridge_ip")
    app_key = cfg.get("app_key")
    if not bridge_ip or not app_key:
        raise HTTPException(status_code=400, detail="Bridge not paired yet.")
    try:
        deleted = await clear_animator_rules(bridge_ip, app_key)
        return {"ok": True, "deleted": deleted}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/effect")
async def api_effect(req: EffectRequest) -> dict[str, Any]:
    cfg = load_config()
    bridge_ip = cfg.get("bridge_ip")
    app_key = cfg.get("app_key")
    if not bridge_ip or not app_key:
        raise HTTPException(status_code=400, detail="Bridge not paired yet.")
    color = (
        HueColor(name=req.color.name, hue_deg=req.color.hue_deg, sat_pct=req.color.sat_pct)
        if req.color
        else None
    )
    try:
        res = await apply_v2_effect(
            bridge_ip=bridge_ip,
            app_key=app_key,
            light_ids=req.light_ids,
            effect=req.effect,
            color=color,
            speed=req.speed,
        )
        return {"ok": True, **res}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
