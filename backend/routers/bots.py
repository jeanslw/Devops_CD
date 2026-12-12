"""BOT 管理路由 - 钉钉/企微/自定义 webhook"""

import pymysql
from fastapi import APIRouter, Depends

from backend.auth import get_db, require_perm, verify_token
from backend.database import Database
from backend.exceptions import ConflictError, DatabaseError, ValidationError
from backend.models import BotRequest
from backend.responses import ok
from backend.services.notification import BOT_TEMPLATE_FIELDS, is_valid_template

router = APIRouter(prefix="/api/bots", tags=["bots"])


@router.get("")
def list_bots(
    db: Database = Depends(get_db),
    username: str = Depends(verify_token),
):
    with db.conn() as conn:
        rows = conn.execute("SELECT id, name, type FROM cd_bots ORDER BY name").fetchall()
        return [dict(r) for r in rows]


@router.post("")
def add_bot(
    req: BotRequest,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.notification-manage")),
):
    if not is_valid_template(req.template, BOT_TEMPLATE_FIELDS):
        raise ValidationError("Invalid Bot message template", error_key="errors.template_invalid")
    with db.conn() as conn:
        try:
            conn.execute(
                "INSERT INTO cd_bots (name,type,webhook_url,template) VALUES (?,?,?,?)",
                (req.name, req.type, req.webhook_url, req.template or ""),
            )
            return ok(
                message=f"Bot '{req.name}' added",
                message_key="bots.added",
            )
        except pymysql.err.IntegrityError as e:
            raise ConflictError(f"Bot '{req.name}' already exists", error_key="errors.bot_already_exists") from e
        except Exception as e:
            raise DatabaseError(f"Failed to add Bot '{req.name}'", error_key="errors.bot_add_failed") from e


@router.delete("/{bid}")
def delete_bot(
    bid: int,
    db: Database = Depends(get_db),
    _user: dict = Depends(require_perm("cd.notification-manage")),
):
    with db.conn() as conn:
        conn.execute("DELETE FROM cd_bots WHERE id=?", (bid,))
        return ok(message="Bot deleted", message_key="bots.deleted")
