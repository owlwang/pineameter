#!/usr/bin/env python3
"""Multi-household & multi-device panel registry for the host console (上位机用户/家庭与设备台账).

Pure stdlib, JSON file persistence with 0600 permissions and atomic rename.
Privacy rules:
- Members carry user-entered demographic labels ONLY (label, age band, gender tag).
- No face images, face embeddings or biometric identifiers are stored here.
- Deleting a household or a device removes registry records only; it never wipes data on a board.
"""
from __future__ import annotations

import copy
import ipaddress
import json
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Mapping

AGE_BANDS = ("未填写", "18岁以下", "18-24", "25-34", "35-49", "50-64", "65岁及以上")
GENDERS = ("未填写", "女", "男", "其他")
REGISTRY_PATH = Path(__file__).resolve().parents[1] / "private-notes" / "panel_registry.json"


def _clean_text(val: Any, field: str, max_len: int, allow_empty: bool = True) -> str:
    if val is None:
        s = ""
    elif isinstance(val, str):
        s = val.strip()
    else:
        raise ValueError(f"{field} 必须是文本")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        raise ValueError(f"{field} 不能包含控制字符")
    if not allow_empty and not s:
        raise ValueError(f"{field} 不能为空")
    if len(s) > max_len:
        raise ValueError(f"{field} 过长（最多 {max_len} 字）")
    return s


def validate_ipv4(text: Any) -> str:
    s = _clean_text(text, "IP 地址", 45, allow_empty=False)
    try:
        addr = ipaddress.IPv4Address(s)
    except Exception as exc:
        raise ValueError(f"无效的 IPv4 地址: {s}") from exc
    if addr.is_multicast or addr.is_unspecified:
        raise ValueError(f"不允许的 IPv4 地址（组播或 0.0.0.0）: {s}")
    return str(addr)


def _norm_members(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("members 必须是数组")
    if len(raw) > 20:
        raise ValueError("单个家庭的成员数上限为 20")
    out: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for m in raw:
        if not isinstance(m, Mapping):
            raise ValueError("成员条目格式不正确")
        label = _clean_text(m.get("label"), "成员称呼", 40, allow_empty=False)
        age_band = m.get("age_band") or "未填写"
        gender = m.get("gender") or "未填写"
        if age_band not in AGE_BANDS:
            raise ValueError(f"年龄段必须是以下之一：{'、'.join(AGE_BANDS)}")
        if gender not in GENDERS:
            raise ValueError(f"性别标签必须是以下之一：{'、'.join(GENDERS)}")
        mid_raw = m.get("member_id")
        if mid_raw:
            mid = _clean_text(mid_raw, "成员编号", 16, allow_empty=False)
            if not all(c.isalnum() or c in "_-" for c in mid) or not mid.isascii():
                raise ValueError("成员编号只允许字母、数字、下划线或短横线")
        else:
            idx = len(seen_ids) + 1
            mid = f"M{idx}"
            while mid in seen_ids:
                idx += 1
                mid = f"M{idx}"
        if mid in seen_ids:
            raise ValueError(f"成员编号重复: {mid}")
        seen_ids.add(mid)
        out.append({"member_id": mid, "label": label, "age_band": age_band, "gender": gender})
    return out


class PanelRegistry:
    """Thread-safe household (用户/家庭) and device (设备) registry."""

    def __init__(self, path: str | Path | None = None, seed_ip: str = "192.0.2.10", seed_now: int | None = None):
        self.path = Path(path) if path is not None else REGISTRY_PATH
        self.lock = threading.RLock()
        self._data = {"version": 1, "households": [], "devices": [], "active_household_id": "", "active_device_id": ""}
        file_existed = self.path.is_file()
        if file_existed:
            self._load()
        now = int(time.time()) if seed_now is None else int(seed_now)
        if not file_existed:
            # Honest initial seed: one editable household with the user's current real board IP (no fake customers).
            try:
                ip0 = validate_ipv4(seed_ip)
            except Exception:
                ip0 = "192.0.2.10"
            hid = "hh_" + secrets.token_hex(3)
            did = "dev_" + secrets.token_hex(3)
            self._data["households"] = [{
                "id": hid,
                "name": "当前测试家庭（可改名）",
                "location": "本地测试环境",
                "note": "初始登记户：来自当前上位机实际连接的目标设备，可自行修改名称、成员与绑定设备。",
                "members": [{"member_id": "M1", "label": "本人（可修改）", "age_band": "未填写", "gender": "未填写"}],
                "created_at": now,
                "updated_at": now,
            }]
            self._data["devices"] = [{
                "id": did,
                "name": "当前松果 CAM",
                "ip": ip0,
                "room": "客厅/桌面测试位",
                "household_id": hid,
                "note": "当前默认设备",
                "created_at": now,
                "updated_at": now,
                "last_probe_ok": None,
                "last_probe_msg": "尚未探测",
                "last_probed_at": None,
            }]
            self._data["active_household_id"] = hid
            self._data["active_device_id"] = did
            self._save()

    def _load(self) -> None:
        try:
            obj = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                hhs = obj.get("households") if isinstance(obj.get("households"), list) else []
                devs = obj.get("devices") if isinstance(obj.get("devices"), list) else []
                self._data = {
                    "version": 1,
                    "households": hhs,
                    "devices": devs,
                    "active_household_id": str(obj.get("active_household_id") or ""),
                    "active_device_id": str(obj.get("active_device_id") or ""),
                }
        except Exception:
            # Keep existing file untouched on corruption; start in-memory empty and report via probe or save on next mutation.
            pass

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except Exception:
            pass
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def _household_idx(self, hid: str) -> int:
        for i, h in enumerate(self._data["households"]):
            if h.get("id") == hid:
                return i
        raise ValueError("指定的家庭不存在")

    def _device_idx(self, did: str) -> int:
        for i, d in enumerate(self._data["devices"]):
            if d.get("id") == did:
                return i
        raise ValueError("指定的设备不存在")

    def upsert_household(self, body: Mapping[str, Any]) -> dict[str, Any]:
        with self.lock:
            name = _clean_text(body.get("name"), "客户/家庭名称", 60, allow_empty=False)
            location = _clean_text(body.get("location"), "地区/位置", 60)
            note = _clean_text(body.get("note"), "备注", 300)
            now = int(time.time())
            hid = str(body.get("id") or "").strip()
            if hid:
                idx = self._household_idx(hid)
                members_in = body.get("members") if "members" in body else self._data["households"][idx]["members"]
                members = _norm_members(members_in)
                rec = dict(self._data["households"][idx])
                rec.update({"name": name, "location": location, "note": note, "members": members, "updated_at": now})
                self._data["households"][idx] = rec
            else:
                members = _norm_members(body.get("members", []))
                hid = "hh_" + secrets.token_hex(3)
                existing = {h["id"] for h in self._data["households"]}
                while hid in existing:
                    hid = "hh_" + secrets.token_hex(3)
                rec = {
                    "id": hid, "name": name, "location": location, "note": note,
                    "members": members, "created_at": now, "updated_at": now,
                }
                self._data["households"].append(rec)
            if body.get("make_active", True):
                self._data["active_household_id"] = hid
            self._save()
            return copy.deepcopy(rec)

    def delete_household(self, hid: str) -> dict[str, Any]:
        with self.lock:
            idx = self._household_idx(hid)
            removed = self._data["households"].pop(idx)
            now = int(time.time())
            for d in self._data["devices"]:
                if d.get("household_id") == hid:
                    d["household_id"] = ""
                    d["updated_at"] = now
            if self._data["active_household_id"] == hid:
                self._data["active_household_id"] = ""
            self._save()
            return {"deleted_id": hid, "name": removed.get("name", "")}

    def upsert_device(self, body: Mapping[str, Any]) -> dict[str, Any]:
        with self.lock:
            name = _clean_text(body.get("name"), "设备名称", 60, allow_empty=False)
            ip = validate_ipv4(body.get("ip"))
            room = _clean_text(body.get("room"), "摆放房间", 40)
            note = _clean_text(body.get("note"), "设备备注", 200)
            hh_id = str(body.get("household_id") or "").strip()
            if hh_id:
                self._household_idx(hh_id)  # foreign-key check
            did = str(body.get("id") or "").strip()
            for d in self._data["devices"]:
                if d.get("ip") == ip and d.get("id") != did:
                    raise ValueError(f"IP {ip} 已登记在设备「{d.get('name')}」下，请直接编辑该设备或更换 IP")
            now = int(time.time())
            if did:
                idx = self._device_idx(did)
                rec = dict(self._data["devices"][idx])
                rec.update({"name": name, "ip": ip, "room": room, "household_id": hh_id, "note": note, "updated_at": now})
                self._data["devices"][idx] = rec
            else:
                did = "dev_" + secrets.token_hex(3)
                existing = {d["id"] for d in self._data["devices"]}
                while did in existing:
                    did = "dev_" + secrets.token_hex(3)
                rec = {
                    "id": did, "name": name, "ip": ip, "room": room, "household_id": hh_id, "note": note,
                    "created_at": now, "updated_at": now,
                    "last_probe_ok": None, "last_probe_msg": "尚未探测", "last_probed_at": None,
                }
                self._data["devices"].append(rec)
            self._data["active_device_id"] = did
            if hh_id and body.get("make_active", True):
                self._data["active_household_id"] = hh_id
            self._save()
            return copy.deepcopy(rec)

    def delete_device(self, did: str) -> dict[str, Any]:
        with self.lock:
            idx = self._device_idx(did)
            removed = self._data["devices"].pop(idx)
            if self._data["active_device_id"] == did:
                self._data["active_device_id"] = ""
            self._save()
            return {"deleted_id": did, "name": removed.get("name", "")}

    def select(self, household_id: str | None = None, device_id: str | None = None) -> dict[str, Any]:
        """Select active household/device; return target_ip to point host console at (or None)."""
        with self.lock:
            hh = str(household_id or "").strip()
            dv = str(device_id or "").strip()
            target_ip = None
            if dv:
                didx = self._device_idx(dv)
                d = self._data["devices"][didx]
                self._data["active_device_id"] = dv
                target_ip = d["ip"]
                if d.get("household_id"):
                    self._data["active_household_id"] = d["household_id"]
            if hh and not dv:
                self._household_idx(hh)
                self._data["active_household_id"] = hh
                # Auto-pick first device bound to this household (if any) so switching a customer points at their box
                bound = [d for d in self._data["devices"] if d.get("household_id") == hh]
                if bound:
                    self._data["active_device_id"] = bound[0]["id"]
                    target_ip = bound[0]["ip"]
            self._save()
            return {
                "active_household_id": self._data["active_household_id"],
                "active_device_id": self._data["active_device_id"],
                "target_ip": target_ip,
            }

    def record_probe(self, device_id: str, ok: bool, message: str) -> None:
        with self.lock:
            idx = self._device_idx(device_id)
            d = self._data["devices"][idx]
            d["last_probe_ok"] = bool(ok)
            d["last_probe_msg"] = _clean_text(message, "探测结果", 160) or "完成"
            d["last_probed_at"] = int(time.time())
            self._save()

    def get_device_ip(self, device_id: str) -> str:
        with self.lock:
            return str(self._data["devices"][self._device_idx(device_id)]["ip"])

    def snapshot(self, current_ip: str = "") -> dict[str, Any]:
        with self.lock:
            out = copy.deepcopy(self._data)
            counts: dict[str, int] = {}
            for d in out["devices"]:
                hid = d.get("household_id") or ""
                if hid:
                    counts[hid] = counts.get(hid, 0) + 1
            for h in out["households"]:
                h["device_count"] = counts.get(h["id"], 0)
            out["current_target_ip"] = current_ip
            out["ok"] = True
            return out
