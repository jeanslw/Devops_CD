"""自定义监控项管理路由 - 支持多指标"""

import csv
import io
import json as _json
import logging
import re
from contextlib import suppress
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from backend.auth import get_db, require_perm, verify_token
from backend.config import settings
from backend.database import Database
from backend.deployers.base import _ssh_cmd, ssh_connect
from backend.exceptions import NotFoundError
from backend.responses import ok
from backend.services.monitor_utils import _make_target

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/custom-monitors", tags=["custom-monitors"])


# ── 安全校验 ──
DANGER_KEYWORDS = [
    "rm -rf",
    "mkfs",
    "shutdown",
    "reboot",
    "dd if=",
    "truncate -s",
    "cat > /dev/",
    "echo > /dev/",
    "chmod 777 /",
    "chown -R",
]


def _validate_monitor_command(command: str):
    """拦截高危命令"""
    cmd_lower = command.lower()
    for kw in DANGER_KEYWORDS:
        if kw in cmd_lower:
            from backend.exceptions import ValidationError

            raise ValidationError(
                message="Command contains a dangerous keyword and has been blocked",
                error_key="errors.dangerous_command",
            )


# ── 请求模型 ──
class MetricDef(BaseModel):
    """单个指标定义"""

    id: int | None = None
    name: str = ""
    field_key: str = ""
    unit: str = ""
    sort_order: int = 0


class CustomMonitorRequest(BaseModel):
    name: str
    command: str
    output_format: str = "auto"  # auto / csv / kv / json
    description: str = ""
    server_ids: str = ""
    enabled: bool = True
    metrics: list[MetricDef] = []


# ── 工具: 多格式解析 ──
def parse_output(raw: str, output_format: str, metrics: list[dict]) -> list[dict]:
    """
    按指定格式解析命令输出, 返回结构化结果.
    每条结果: { metric_name, field_key, value: float|None, unit, entity: dict }
    entity 包含行级标签(如 CSV 第一列作为实体标识).
    """
    if not raw or not raw.strip():
        return []

    fmt = (output_format or "auto").strip().lower()

    if fmt == "csv":
        return _parse_csv(raw, metrics)
    elif fmt == "kv":
        return _parse_kv(raw, metrics)
    elif fmt == "json":
        return _parse_json(raw, metrics)
    else:
        return _parse_auto(raw, metrics)


def _parse_csv(raw: str, metrics: list[dict]) -> list[dict]:
    """CSV/TSV/空白分隔解析: 第一行表头, 后续每行是一条实体, 自动识别分隔符, 失败时按空白拆分"""
    results: list[dict] = []
    text = raw.strip()
    if not text:
        return results

    delim = None
    with suppress(Exception):
        delim = csv.Sniffer().sniff(text[:4096], delimiters=",\t;|").delimiter

    lines = text.split("\n")
    if delim:
        reader = csv.DictReader(io.StringIO(text), delimiter=delim)
        headers = [h.strip() for h in (reader.fieldnames or [])]
        rows = list(reader)
    else:
        split_lines = [re.split(r"\s+", line.strip()) for line in lines if line.strip()]
        if len(split_lines) < 2:
            return results
        headers = split_lines[0]
        rows = []
        for parts in split_lines[1:]:
            if len(parts) == len(headers) + 1:
                row = {"": parts[0]}
                for h, v in zip(headers, parts[1:], strict=True):
                    row[h] = v
            else:
                row = dict(zip(headers, parts))  # noqa: B905
            rows.append(row)

    for row in rows:
        entity = {k: (v.strip() if isinstance(v, str) else v) for k, v in row.items()}
        entity_label = entity.pop("", "") or (next(iter(entity.values())) if entity else "")
        for m in metrics:
            fk = m.get("field_key", "").strip()
            if not fk:
                continue
            val_str = str(entity.get(fk, "") or "")
            val = _try_float(val_str)
            results.append(
                {
                    "metric_name": m.get("name", fk),
                    "field_key": fk,
                    "value": val,
                    "raw_val": val_str,
                    "unit": m.get("unit", ""),
                    "entity": entity,
                    "entity_label": entity_label,
                }
            )
    return results


def _parse_kv(raw: str, metrics: list[dict]) -> list[dict]:
    """key=value 或 key: value 解析"""
    results = []
    kv_map = {}
    for line in raw.strip().split("\n"):
        line = line.strip()
        m = re.match(r"^([^=:]+)[=:]\s*(.*)", line)
        if m:
            kv_map[m.group(1).strip()] = m.group(2).strip()

    for metric in metrics:
        fk = metric.get("field_key", "").strip()
        if not fk or fk not in kv_map:
            continue
        val_str = kv_map[fk]
        val = _try_float(val_str)
        results.append(
            {
                "metric_name": metric.get("name", fk),
                "field_key": fk,
                "value": val,
                "raw_val": val_str,
                "unit": metric.get("unit", ""),
                "entity": kv_map,
                "entity_label": "",
            }
        )
    return results


def _parse_json(raw: str, metrics: list[dict]) -> list[dict]:
    """JSON 解析: 支持对象或数组"""
    results: list[dict] = []
    try:
        data = _json.loads(raw)
    except Exception:
        return results

    items = data if isinstance(data, list) else [data]
    for obj in items:
        if not isinstance(obj, dict):
            continue
        entity_label = str(next(iter(obj.values()))) if obj else ""
        for m in metrics:
            fk = m.get("field_key", "").strip()
            if not fk:
                continue
            val = _json_get(obj, fk)
            if val is None:
                continue
            val_str = str(val)
            num = _try_float(val_str)
            results.append(
                {
                    "metric_name": m.get("name", fk),
                    "field_key": fk,
                    "value": num,
                    "raw_val": val_str,
                    "unit": m.get("unit", ""),
                    "entity": obj,
                    "entity_label": entity_label,
                }
            )
    return results


def _parse_auto(raw: str, metrics: list[dict]) -> list[dict]:
    """auto 模式: 优先 CSV, 失败回退单值"""
    if metrics and metrics[0].get("field_key", "").strip():
        r = _parse_csv(raw, metrics)
        if r:
            return r
    val = _parse_number(raw)
    if val is None:
        return []
    label = (metrics[0].get("name") if metrics else "") or "value"
    return [
        {
            "metric_name": label,
            "field_key": "",
            "value": val,
            "raw_val": str(val),
            "unit": metrics[0].get("unit", "") if metrics else "",
            "entity": {},
            "entity_label": "",
        }
    ]


def _parse_number(raw: str) -> float | None:
    """从命令输出中提取数值"""
    if not raw:
        return None
    text = raw.strip()
    try:
        return float(text)
    except ValueError:
        pass
    for line in reversed(text.split("\n")):
        m = re.search(r"[-+]?\d+\.?\d*", line.strip())
        if m:
            try:
                return float(m.group())
            except ValueError:
                continue
    return None


def _try_float(s: str) -> float | None:
    """尝试转 float, 去百分号/逗号/容量单位后缀(G/M/K/T/B)"""
    s = (s or "").strip()
    if not s:
        return None
    s = s.rstrip("%").replace(",", "")
    s = re.sub(r"(?i)([kmgtp]i?b?|b)$", r"", s)
    try:
        return float(s)
    except ValueError:
        return None


def _json_get(obj: dict, path: str):
    """简易 JSON path 取值, 支持 'a.b.c'"""
    cur = obj
    for seg in path.split("."):
        if isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        else:
            return None
    return cur


def _diagnose_parse(raw: str, metrics: list[dict]) -> dict | None:
    """解析结果为空时提取原始输出中的可用字段"""
    if not metrics or not raw.strip():
        return None

    text = raw.strip()
    lines = text.split("\n")
    if len(lines) < 2:
        return None

    delim = None
    with suppress(Exception):
        delim = csv.Sniffer().sniff(text[:4096], delimiters=",\t;|").delimiter

    if delim:
        headers = [h.strip() for h in lines[0].split(delim)]
    else:
        headers = [h.strip() for h in re.split(r"\s+", lines[0].strip()) if h]

    configured_keys = [m.get("field_key", "").strip() for m in metrics if m.get("field_key", "").strip()]

    matched_headers = [h for h in headers if h in configured_keys]
    unmatched_keys = [k for k in configured_keys if k not in headers]

    return {
        "available_headers": headers,
        "configured_keys": configured_keys,
        "matched_headers": matched_headers,
        "unmatched_keys": unmatched_keys,
        "hint": (
            "field_key must exactly match the output header (case-sensitive). "
            "If the header is Chinese (e.g. '已用%'), set field_key to that Chinese text, "
            "or prepend LANG=C to force English output (e.g. LANG=C df -h)."
            if unmatched_keys and len(unmatched_keys) == len(configured_keys)
            else ""
        ),
        "hint_key": (
            "customMonitor.fieldKeyHint" if unmatched_keys and len(unmatched_keys) == len(configured_keys) else ""
        ),
    }


# ── 指标 DB 操作 ──
def _save_metrics(conn, monitor_id: int, metrics: list[MetricDef]):
    """全量替换监控项的指标定义"""
    conn.execute("DELETE FROM cd_custom_monitor_metrics WHERE monitor_id=?", (monitor_id,))
    for m in metrics:
        if not m.name.strip() or not m.field_key.strip():
            continue
        conn.execute(
            "INSERT INTO cd_custom_monitor_metrics (monitor_id, name, field_key, unit, sort_order) VALUES (?,?,?,?,?)",
            (monitor_id, m.name.strip(), m.field_key.strip(), m.unit.strip(), m.sort_order),
        )


def _load_metrics(conn, monitor_id: int) -> list[dict]:
    """加载指标列表"""
    rows = conn.execute(
        "SELECT * FROM cd_custom_monitor_metrics WHERE monitor_id=? ORDER BY sort_order, id",
        (monitor_id,),
    ).fetchall()
    return [dict(r) for r in rows]


# ── CRUD ──
@router.get("")
def list_monitors(
    db: Annotated[Database, Depends(get_db)],
    username: Annotated[str, Depends(verify_token)],
):
    """获取所有自定义监控项 (含指标)"""
    with db.conn() as conn:
        rows = conn.execute("SELECT * FROM cd_custom_monitors ORDER BY created_at DESC").fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item["metrics"] = _load_metrics(conn, item["id"])
            result.append(item)
    return result


@router.post("")
def create_monitor(
    req: CustomMonitorRequest,
    db: Annotated[Database, Depends(get_db)],
    _user: Annotated[dict, Depends(require_perm("cd.server-manage"))],
):
    """创建自定义监控项 (需服务器管理权限)"""
    _validate_monitor_command(req.command)
    with db.conn() as conn:
        cur = conn.execute(
            "INSERT INTO cd_custom_monitors (name, command, output_format, description, server_ids, enabled) "
            "VALUES (?,?,?,?,?,?)",
            (req.name, req.command, req.output_format, req.description, req.server_ids, 1 if req.enabled else 0),
        )
        new_id = cur.lastrowid
        if req.metrics:
            _save_metrics(conn, new_id, req.metrics)
    return ok(
        message=f"Monitor '{req.name}' created",
        message_key="customMonitor.created",
    )


@router.put("/{monitor_id}")
def update_monitor(
    monitor_id: int,
    req: CustomMonitorRequest,
    db: Annotated[Database, Depends(get_db)],
    _user: Annotated[dict, Depends(require_perm("cd.server-manage"))],
):
    """更新自定义监控项 (需服务器管理权限)"""
    _validate_monitor_command(req.command)
    with db.conn() as conn:
        existing = conn.execute("SELECT id FROM cd_custom_monitors WHERE id=?", (monitor_id,)).fetchone()
        if not existing:
            raise NotFoundError("Monitor not found", error_key="errors.monitor_not_found")

        conn.execute(
            "UPDATE cd_custom_monitors SET name=?, command=?, output_format=?, description=?, "
            "server_ids=?, enabled=? WHERE id=?",
            (
                req.name,
                req.command,
                req.output_format,
                req.description,
                req.server_ids,
                1 if req.enabled else 0,
                monitor_id,
            ),
        )
        _save_metrics(conn, monitor_id, req.metrics)
    return ok(
        message=f"Monitor '{req.name}' updated",
        message_key="customMonitor.updated",
    )


@router.delete("/{monitor_id}")
def delete_monitor(
    monitor_id: int,
    db: Annotated[Database, Depends(get_db)],
    _user: Annotated[dict, Depends(require_perm("cd.server-manage"))],
):
    """删除自定义监控项 (级联删除指标)"""
    with db.conn() as conn:
        conn.execute("DELETE FROM cd_custom_monitor_metrics WHERE monitor_id=?", (monitor_id,))
        conn.execute("DELETE FROM cd_custom_monitors WHERE id=?", (monitor_id,))
    return ok(message="Monitor deleted", message_key="customMonitor.deleted")


@router.post("/{monitor_id}/test")
def test_monitor(
    monitor_id: int,
    db: Annotated[Database, Depends(get_db)],
    _user: Annotated[dict, Depends(require_perm("cd.server-manage"))],
):
    """测试运行自定义监控命令, 返回每台服务器的解析后结构化结果"""
    with db.conn() as conn:
        row = conn.execute("SELECT * FROM cd_custom_monitors WHERE id=?", (monitor_id,)).fetchone()
        if not row:
            return {"success": False, "detail": "not found"}
        monitor = dict(row)
        metrics = _load_metrics(conn, monitor_id)
        server_ids_str = (monitor.get("server_ids") or "").strip()
        if server_ids_str:
            ids = [int(x) for x in server_ids_str.split(",") if x.strip().isdigit()]
            if ids:
                placeholders = ", ".join(["?"] * len(ids))
                query = f"SELECT * FROM cd_servers WHERE id IN ({placeholders})"  # nosec
                servers = conn.execute(query, ids).fetchall()
            else:
                servers = []
        else:
            servers = conn.execute("SELECT * FROM cd_servers WHERE type IN ('ssh','docker','podman')").fetchall()

    results = []
    for server in servers:
        server = dict(server)
        try:
            target = _make_target(server)
            ssh = ssh_connect(target, settings.ssh_timeout)
            try:
                out = (_ssh_cmd(ssh, monitor["command"]) or "").strip()
            finally:
                with suppress(Exception):
                    ssh.close()

            parsed = parse_output(out, monitor.get("output_format", "auto"), metrics)
            result_item = {
                "server_id": server["id"],
                "server_name": server["name"],
                "host": server["host"],
                "output": out,
                "parsed": parsed,
                "error": "",
            }
            if (not parsed) and out.strip() and metrics:
                diag = _diagnose_parse(out, metrics)
                if diag:
                    result_item["diagnostic"] = diag
            results.append(result_item)
        except Exception as e:
            logger.error(f"Custom monitor test failed for server {server.get('id')}", exc_info=e)
            results.append(
                {
                    "server_id": server["id"],
                    "server_name": server.get("name", "?"),
                    "host": server.get("host", "?"),
                    "output": "",
                    "parsed": [],
                    "error": "Command execution failed. Please contact the administrator.",
                    "error_key": "customMonitor.commandFailed",
                }
            )

    return {"success": True, "results": results}
