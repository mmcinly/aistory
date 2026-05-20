from __future__ import annotations

import json
import logging
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.logging import exception_log_fields, log_event
from app.db.session import SessionLocal
from app.db.utils import new_id, utc_now
from app.models.chapter import Chapter
from app.models.llm_preset import LLMPreset
from app.models.project import Project
from app.models.project_task import ProjectTask
from app.models.structured_memory import (
    ENTITY_ATTRIBUTES_SCHEMA_V1,
    MemoryEntity,
    RECOMMENDED_RELATION_TYPES,
    RELATION_ATTRIBUTES_SCHEMA_V1,
    RELATION_TYPE_HINTS_V1,
)
from app.schemas.memory_update import MAX_OPS_V1, MemoryUpdateV1Request
from app.services.generation_service import prepare_llm_call
from app.services.json_repair_service import repair_json_once
from app.services.llm_key_resolver import resolve_api_key_for_project
from app.services.llm_task_preset_resolver import resolve_task_llm_config
from app.services.llm_retry import (
    LlmRetryExhausted,
    call_llm_and_record_with_retries,
    task_llm_max_attempts,
    task_llm_retry_base_seconds,
    task_llm_retry_jitter,
    task_llm_retry_max_seconds,
)
from app.services.memory_update_service import propose_chapter_memory_change_set
from app.services.output_contracts import contract_for_task
from app.services.project_task_event_service import emit_and_enqueue_project_task

logger = logging.getLogger("katnis")


GRAPH_AUTO_UPDATE_KIND = "graph_auto_update"

_MAX_EXISTING_ENTITIES_IN_PROMPT = 200
_MAX_CHAPTER_CHARS = 40000
_ID_POOL_SIZE = 24

_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _compact_json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _resolve_graph_llm_call(
    *,
    db: Session,
    project: Project,
    actor_user_id: str,
) -> tuple[object, str] | None:
    missing_key_exc: AppError | None = None
    try:
        resolved_task = resolve_task_llm_config(
            db,
            project=project,
            user_id=actor_user_id,
            task_key=GRAPH_AUTO_UPDATE_KIND,
            header_api_key=None,
        )
    except OperationalError:
        resolved_task = None
    except AppError as exc:
        if str(exc.code or "") != "LLM_KEY_MISSING":
            raise
        missing_key_exc = exc
        resolved_task = None

    if resolved_task is not None:
        return resolved_task.llm_call, str(resolved_task.api_key)

    preset = db.get(LLMPreset, project.id)
    if preset is None:
        if missing_key_exc is not None:
            raise missing_key_exc
        return None

    api_key = resolve_api_key_for_project(db, project=project, user_id=actor_user_id, header_api_key=None)
    return prepare_llm_call(preset), str(api_key)


def _truncate(text: str | None, *, limit: int) -> str:
    raw = str(text or "")
    if len(raw) <= limit:
        return raw
    return raw[:limit]


def memory_update_changeset_key_from_task_idempotency_key(task_key: str) -> str:
    """
    Returns a <=64 chars idempotency key for MemoryUpdateV1Request derived from ProjectTask.idempotency_key.
    """
    raw = str(task_key or "").strip()
    if not raw:
        return f"graphupd-{new_id()[:12]}"
    import hashlib

    h = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return f"graphupd-{h}"


def build_graph_auto_update_prompt_v1(
    *,
    project_id: str,
    chapter: Chapter,
    existing_entities: list[dict[str, Any]],
    new_entity_id_pool: list[str],
    new_evidence_id_pool: list[str],
    focus: str | None,
) -> tuple[str, str]:
    """
    Prompt contract (v1):

    Output must conform to `memory_update_v1` JSON contract (ops list).
    We restrict target_table to: entities / relations / events / evidence.
    """

    pid = str(project_id or "").strip()
    cid = str(getattr(chapter, "id", "") or "").strip()
    focus_text = (focus or "").strip()

    system = (
        "浣犳槸灏忚鍐欎綔鍔╂墜锛岃礋璐ｅ湪绔犺妭瀹氱鍚庯紝鎶婃湰绔犱腑娑夊強鐨勪汉鐗?缁勭粐/鍦扮偣绛夊疄浣撲笌浜虹墿鍏崇郴鎶藉彇涓恒€岀粨鏋勫寲璁板繂-鍥捐氨搴曞骇銆嶃€俓n"
        "浣犲繀椤诲彧杈撳嚭涓€涓?JSON object锛堝厑璁镐娇鐢?```json 浠ｇ爜鍧楀寘瑁癸級銆備笉瑕佽緭鍑轰换浣曞叾瀹冩枃瀛椼€俓n"
        "schema: memory_update_v1\n"
        "\n"
        "杈撳嚭蹇呴』鏄竴涓?JSON object锛歕n"
        "{\n"
        '  "title": "绠€鐭爣棰?,\n'
        '  "summary_md": "鍙€夛細鐢?Markdown 绠€杩版湰娆℃洿鏂版剰鍥?,\n'
        '  "ops": [ { ... } ]\n'
        "}\n"
        "\n"
        "瑙勫垯锛歕n"
        f"- ops 蹇呴』鏄暟缁勶紙鍏佽涓虹┖鏁扮粍锛屽綋鏈珷娌℃湁鏄庣‘鍙娊鍙栨洿鏂版椂锛夛紝涓旈暱搴?<= {MAX_OPS_V1}\n"
        "- 鍙厑璁?target_table: entities | relations | events | evidence锛堜笉瑕佽緭鍑?foreshadows锛塡n"
        "- op=upsert 鏃?after 蹇呭～锛沷p=delete 鏃?target_id 蹇呭～涓?after 蹇呴』涓?null\n"
        "- 涓嶈鎹忛€犱俊鎭細淇℃伅涓嶈冻鍒欏畞鍙皯鍐橽n"
        "\n"
        "鍏崇郴绫诲瀷瑙勮寖锛歕n"
        "- relation_type 浼樺厛浣跨敤鎺ㄨ崘闆嗗悎锛堣 user 杈撳叆锛夛紱鑻ョ‘闇€鑷畾涔夛紝浣跨敤 snake_case 涓旇涔夋竻鏅般€俓n"
        "- 瀵规湁鏂瑰悜鎬х殑鍏崇郴锛堝 owes/leader_of 绛夛級锛岃閬靛惊 user 杈撳叆涓殑 direction hints銆俓n"
        "\n"
        "灞炴€у瓧娈佃鑼冿細\n"
        "- entities.after.attributes / relations.after.attributes 鍙娇鐢?user 杈撳叆涓?schema_v1 鍒楀嚭鐨?keys锛堝叾浣欎笉瑕佽緭鍑猴級銆俓n"
        "- 鑻ュ叧绯绘秹鍙婃槑纭殑鍏蜂綋浜嬩欢锛堝 betrayed/owes/protects锛夛紝鍙湪 relations.after.attributes.context_md 鍐欏叆 1~3 鍙ヨ澧冩憳瑕侊紙閰嶅悎 evidence 鍥炴斁锛夈€俓n"
        "\n"
        "璇佹嵁涓庡紩鐢細\n"
        "- 瀵规瘡鏉″叧閿叧绯伙紝灏介噺鎻愪緵 evidence锛氭柊澧?evidence(op=upsert,target_table=evidence) 骞跺湪瀵瑰簲瀹炰綋/鍏崇郴 op 鐨?evidence_ids 寮曠敤銆俓n"
        "- evidence.after.source_type 鍥哄畾涓?\"chapter\"锛宻ource_id 鍥哄畾涓烘湰绔?chapter_id銆俓n"
        "- evidence.after.quote_md 鏀惧叆鏈珷鍘熸枃鐨勫叧閿墖娈碉紙Markdown 鍏佽锛夈€俓n"
        "\n"
        "ID 瑙勫垯锛堥潪甯搁噸瑕侊級锛歕n"
        "- existing_entities 鐨勫瓧娈靛悕鏄?id锛堜笉鏄?entity_id锛夈€備綘鍙兘浣跨敤 existing_entities[].id 鎴?new_entity_id_pool 閲岀殑鏂?id銆俓n"
        "- 浣犲彧鑳戒娇鐢?new_evidence_id_pool 閲岀殑 id锛堢敤浜?evidence 鐨?target_id锛屽苟琚?evidence_ids 寮曠敤锛夈€俓n"
        "- 涓嶈鑷缂栭€犱换浣?id锛堥伩鍏嶄笌鏃㈡湁鏁版嵁鍐茬獊锛夈€俓n"
        "\n"
        "瀛楁鍚嶇ず渚嬶紙闈炲父閲嶈锛涗笉瑕佽緭鍑?from_id/to_id/entity_id 绛夐敊璇瓧娈碉級锛歕n"
        "- entities.after: {entity_type,name,summary_md,attributes}\n"
        "- relations.after: {from_entity_id,to_entity_id,relation_type,description_md,attributes}\n"
        "- events.after: {chapter_id,event_type,title,content_md,attributes}\n"
        "- evidence.after: {source_type:'chapter',source_id:chapter_id,quote_md,attributes}\n"
        "\n"
        "绀轰緥锛坮elation upsert锛夛細\n"
        "{\n"
        '  \"op\": \"upsert\",\n'
        '  \"target_table\": \"relations\",\n'
        '  \"target_id\": null,\n'
        '  \"after\": {\n'
        '    \"from_entity_id\": \"<use existing_entities[].id or new_entity_id_pool>\",\n'
        '    \"to_entity_id\": \"<use existing_entities[].id or new_entity_id_pool>\",\n'
        '    \"relation_type\": \"friend\",\n'
        '    \"description_md\": \"...\",\n'
        '    \"attributes\": {}\n'
        "  },\n"
        '  \"evidence_ids\": [\"<use new_evidence_id_pool>\"]\n'
        "}\n"
    )

    user = (
        f"project_id: {pid}\n"
        f"chapter_id: {cid}\n"
        f"chapter_number: {int(getattr(chapter, 'number', 0) or 0)}\n"
        f"chapter_title: {str(getattr(chapter, 'title', '') or '')}\n\n"
        "=== focus (optional) ===\n"
        f"{focus_text}\n\n"
        "=== relation_type_recommended ===\n"
        f"{_compact_json_dumps(list(RECOMMENDED_RELATION_TYPES))}\n\n"
        "=== relation_type_hints_v1 (direction guidance; optional) ===\n"
        f"{_compact_json_dumps(RELATION_TYPE_HINTS_V1)}\n\n"
        "=== entity_attributes_schema_v1 (suggested keys; not enforced) ===\n"
        f"{_compact_json_dumps(ENTITY_ATTRIBUTES_SCHEMA_V1)}\n\n"
        "=== relation_attributes_schema_v1 (suggested keys; not enforced) ===\n"
        f"{_compact_json_dumps(RELATION_ATTRIBUTES_SCHEMA_V1)}\n\n"
        "=== existing_entities (id + name) ===\n"
        f"{_compact_json_dumps(existing_entities)}\n\n"
        "=== new_entity_id_pool (use for new entities) ===\n"
        f"{_compact_json_dumps(new_entity_id_pool)}\n\n"
        "=== new_evidence_id_pool (use for new evidence) ===\n"
        f"{_compact_json_dumps(new_evidence_id_pool)}\n\n"
        "=== chapter_plan ===\n"
        f"{str(getattr(chapter, 'plan', '') or '')}\n\n"
        "=== chapter_content_md ===\n"
        f"{_truncate(str(getattr(chapter, 'content_md', '') or ''), limit=_MAX_CHAPTER_CHARS)}\n"
    )

    return system, user


def _filter_attributes(
    attributes: object,
    *,
    allowed_keys: set[str],
) -> tuple[dict[str, Any] | None, list[str]]:
    if not isinstance(attributes, dict):
        return None, []
    kept: dict[str, Any] = {}
    dropped: list[str] = []
    for k, v in attributes.items():
        key = str(k or "").strip()
        if not key:
            continue
        if key in allowed_keys:
            kept[key] = v
        else:
            dropped.append(key)
    return (kept if kept else None), dropped


def graph_auto_update_v1(
    *,
    project_id: str,
    actor_user_id: str,
    request_id: str,
    chapter_id: str,
    change_set_idempotency_key: str,
    focus: str | None,
) -> dict[str, Any]:
    """
    Fail-soft AI propose:
    - Calls LLM to generate a MemoryUpdateV1Request (entities/relations/events/evidence)
    - Proposes a MemoryChangeSet for the chapter (apply/rollback supported)
    """

    pid = str(project_id or "").strip()
    cid = str(chapter_id or "").strip()
    actor = str(actor_user_id or "").strip()
    req = str(request_id or "").strip() or f"graph_auto_update:{new_id()}"
    idem = str(change_set_idempotency_key or "").strip()

    if not pid:
        return {"ok": False, "reason": "project_id_empty"}
    if not cid:
        return {"ok": False, "project_id": pid, "reason": "chapter_id_empty"}
    if not actor:
        return {"ok": False, "project_id": pid, "reason": "actor_user_id_missing"}
    if len(idem) < 8 or len(idem) > 64:
        return {"ok": False, "project_id": pid, "reason": "idempotency_key_invalid"}

    resolved_api_key = ""
    prompt_system = ""
    prompt_user = ""
    llm_call = None

    db = SessionLocal()
    try:
        project = db.get(Project, pid)
        if project is None:
            return {"ok": False, "project_id": pid, "reason": "project_not_found"}

        chapter = db.get(Chapter, cid)
        if chapter is None or str(getattr(chapter, "project_id", "")) != pid:
            return {"ok": False, "project_id": pid, "chapter_id": cid, "reason": "chapter_not_found"}
        if str(getattr(chapter, "status", "") or "") != "done":
            return {"ok": False, "project_id": pid, "chapter_id": cid, "reason": "chapter_not_done"}

        resolved = _resolve_graph_llm_call(db=db, project=project, actor_user_id=actor)
        if resolved is None:
            return {"ok": False, "project_id": pid, "reason": "llm_preset_missing"}

        # Existing entities help the model refer to stable IDs for relations.
        rows = (
            db.execute(
                select(MemoryEntity)
                .where(
                    MemoryEntity.project_id == pid,
                    MemoryEntity.deleted_at.is_(None),
                )
                .order_by(MemoryEntity.updated_at.desc(), MemoryEntity.id.desc())
                .limit(_MAX_EXISTING_ENTITIES_IN_PROMPT)
            )
            .scalars()
            .all()
        )
        existing_entities = [
            {
                "id": str(r.id),
                "entity_type": str(r.entity_type or "generic"),
                "name": str(r.name or ""),
            }
            for r in rows
            if str(getattr(r, "id", "") or "").strip() and str(getattr(r, "name", "") or "").strip()
        ]

        new_entity_id_pool = [new_id() for _ in range(_ID_POOL_SIZE)]
        new_evidence_id_pool = [new_id() for _ in range(_ID_POOL_SIZE)]

        prompt_system, prompt_user = build_graph_auto_update_prompt_v1(
            project_id=pid,
            chapter=chapter,
            existing_entities=existing_entities,
            new_entity_id_pool=new_entity_id_pool,
            new_evidence_id_pool=new_evidence_id_pool,
            focus=focus,
        )

        llm_call, resolved_api_key = resolved
    except Exception as exc:
        return {"ok": False, "project_id": pid, "reason": "prepare_failed", "error_type": type(exc).__name__}
    finally:
        db.close()

    if llm_call is None:
        return {"ok": False, "project_id": pid, "reason": "llm_call_prepare_failed"}
    if not prompt_system.strip() and not prompt_user.strip():
        return {"ok": False, "project_id": pid, "reason": "prompt_empty"}

    llm_attempts: list[dict[str, Any]] = []
    try:
        base_max_tokens = llm_call.params.get("max_tokens")

        def _clamp_max_tokens(limit: int) -> int:
            if isinstance(base_max_tokens, int) and base_max_tokens > 0:
                return min(int(limit), int(base_max_tokens))
            return int(limit)

        retry_system = (
            prompt_system
            + "\n"
            + "銆愰噸璇曟ā寮忋€戜笂涓€杞皟鐢ㄥけ璐?瓒呮椂銆傝杈撳嚭鏇寸煭銆佹洿淇濆畧鐨勫浘璋辨洿鏂版彁璁細\n"
            + "- 鍙緭鍑鸿８ JSON锛堜笉瑕?Markdown锛屼笉瑕佷唬鐮佸潡锛塡n"
            + "- ops 鏁伴噺 <= 32锛涘彧鎶藉彇鏈€纭畾鐨勫疄浣?鍏崇郴/璇佹嵁锛屼笉瑕佺┓涓綷n"
            + "- 涓ユ牸閬靛畧 memory_update_v1 瀛楁鍚嶏紙target_table/target_id/after/evidence_ids 绛夛級\n"
        )

        max_attempts = task_llm_max_attempts(default=3)
        recorded, llm_attempts = call_llm_and_record_with_retries(
            logger=logger,
            request_id=req,
            actor_user_id=actor,
            project_id=pid,
            chapter_id=cid,
            run_type="graph_auto_update_auto_propose",
            api_key=str(resolved_api_key),
            prompt_system=prompt_system,
            prompt_user=prompt_user,
            llm_call=llm_call,
            run_params_extra_json={
                "task": GRAPH_AUTO_UPDATE_KIND,
                "schema_version": "memory_update_v1",
                "chapter_id": cid,
            },
            max_attempts=max_attempts,
            retry_prompt_system=retry_system,
            llm_call_overrides_by_attempt={
                1: {"temperature": 0.2, "max_tokens": _clamp_max_tokens(2048)},
                2: {"temperature": 0.1, "max_tokens": _clamp_max_tokens(1024)},
                3: {"temperature": 0.0, "max_tokens": _clamp_max_tokens(512)},
            },
            backoff_base_seconds=task_llm_retry_base_seconds(),
            backoff_max_seconds=task_llm_retry_max_seconds(),
            jitter=task_llm_retry_jitter(),
        )
    except LlmRetryExhausted as exc:
        log_event(
            logger,
            "warning",
            event="GRAPH_AUTO_UPDATE_LLM_ERROR",
            project_id=pid,
            chapter_id=cid,
            run_id=exc.run_id,
            error_type=str(exc.error_type),
            **exception_log_fields(exc.last_exception),
        )
        return {
            "ok": False,
            "project_id": pid,
            "chapter_id": cid,
            "reason": "llm_call_failed",
            "run_id": exc.run_id,
            "error_type": exc.error_type,
            "error_message": exc.error_message[:400],
            "attempts": list(exc.attempts or []),
            "error": {
                "code": exc.error_code or "LLM_CALL_FAILED",
                "details": {"attempts": list(exc.attempts or [])},
            },
        }

    contract = contract_for_task("memory_update")
    parsed = contract.parse(recorded.text, finish_reason=recorded.finish_reason)
    repair_run_id: str | None = None
    warnings = list(parsed.warnings or [])
    if len(list(llm_attempts or [])) >= 2:
        warnings.append("llm_retry_used")
    if parsed.parse_error is not None:
        repair_schema = (
            "{\n"
            '  "title": string | null,\n'
            '  "summary_md": string | null,\n'
            '  "ops": [\n'
            "    {\n"
            '      "op": "upsert" | "delete",\n'
            '      "target_table": "entities" | "relations" | "events" | "evidence",\n'
            '      "target_id": string | null,\n'
            '      "after": object | null,\n'
            '      "evidence_ids": [string]\n'
            "    }\n"
            "  ]\n"
            "}\n"
        )

        repair_req = f"{req}:repair"
        if len(repair_req) > 64:
            repair_req = repair_req[:64]
        repair = repair_json_once(
            request_id=repair_req,
            actor_user_id=actor,
            project_id=pid,
            chapter_id=cid,
            api_key=str(resolved_api_key),
            llm_call=llm_call,
            raw_output=recorded.text,
            schema=repair_schema,
            expected_root="object",
            origin_run_id=recorded.run_id,
            origin_task=GRAPH_AUTO_UPDATE_KIND,
        )
        repair_run_id = str(repair.get("repair_run_id") or "").strip() or None
        warnings.extend(list(repair.get("warnings") or []))

        if bool(repair.get("ok")) and isinstance(repair.get("value"), dict):
            repaired_text = str(repair.get("raw_json") or "").strip()
            parsed2 = contract.parse(repaired_text, finish_reason=str(repair.get("finish_reason") or "").strip() or None)
            if parsed2.parse_error is None:
                parsed = parsed2
            else:
                parse_error = parsed2.parse_error if isinstance(parsed2.parse_error, dict) else {"message": str(parsed2.parse_error or "")}
                if isinstance(parse_error, dict):
                    parse_error = dict(parse_error)
                    if repair_run_id:
                        parse_error["repair_run_id"] = repair_run_id
                    parse_error["original_parse_error"] = parsed.parse_error
                return {
                    "ok": False,
                    "project_id": pid,
                    "chapter_id": cid,
                    "reason": "parse_failed",
                    "run_id": recorded.run_id,
                    "repair_run_id": repair_run_id,
                    "finish_reason": recorded.finish_reason,
                    "warnings": warnings,
                    "parse_error": parse_error,
                }
        else:
            parse_error = parsed.parse_error if isinstance(parsed.parse_error, dict) else {"message": str(parsed.parse_error or "")}
            if isinstance(parse_error, dict):
                parse_error = dict(parse_error)
                if repair_run_id:
                    parse_error["repair_run_id"] = repair_run_id
                if repair.get("reason"):
                    parse_error["repair_reason"] = repair.get("reason")
                if repair.get("parse_error"):
                    parse_error["repair_parse_error"] = repair.get("parse_error")
                if repair.get("error_message"):
                    parse_error["repair_error_message"] = repair.get("error_message")
            return {
                "ok": False,
                "project_id": pid,
                "chapter_id": cid,
                "reason": "parse_failed",
                "run_id": recorded.run_id,
                "repair_run_id": repair_run_id,
                "finish_reason": recorded.finish_reason,
                "warnings": warnings,
                "parse_error": parse_error,
            }

    ops = list(parsed.data.get("ops") or [])
    if not ops:
        warnings.append("graph_auto_update_noop")
        return {
            "ok": True,
            "project_id": pid,
            "chapter_id": cid,
            "run_id": recorded.run_id,
            "repair_run_id": repair_run_id,
            "finish_reason": recorded.finish_reason,
            "warnings": warnings,
            "no_op": True,
        }

    warnings_extra: list[str] = []
    allowed_tables = {"entities", "relations", "events", "evidence"}
    for op in ops:
        if not isinstance(op, dict):
            continue
        target_table = str(op.get("target_table") or "").strip()
        if target_table and target_table not in allowed_tables:
            return {
                "ok": False,
                "project_id": pid,
                "chapter_id": cid,
                "reason": "unsupported_target_table",
                "run_id": recorded.run_id,
                "target_table": target_table,
            }

        after = op.get("after")
        if not isinstance(after, dict):
            continue

        if target_table == "evidence":
            st = str(after.get("source_type") or "").strip()
            if st and st != "chapter":
                return {
                    "ok": False,
                    "project_id": pid,
                    "chapter_id": cid,
                    "reason": "evidence_source_type_mismatch",
                    "run_id": recorded.run_id,
                    "source_type": st,
                }
            if not st:
                after["source_type"] = "chapter"

            sid = str(after.get("source_id") or "").strip()
            if sid and sid != cid:
                return {
                    "ok": False,
                    "project_id": pid,
                    "chapter_id": cid,
                    "reason": "evidence_source_id_mismatch",
                    "run_id": recorded.run_id,
                    "source_id": sid,
                }
            if not sid:
                after["source_id"] = cid

        if target_table == "entities":
            attrs, dropped = _filter_attributes(after.get("attributes"), allowed_keys=set(ENTITY_ATTRIBUTES_SCHEMA_V1.keys()))
            if dropped:
                warnings_extra.append(f"graph_auto_update:dropped_entity_attributes_keys:{sorted(set(dropped))}")
            after["attributes"] = attrs

        if target_table == "relations":
            rtype = str(after.get("relation_type") or "related_to").strip() or "related_to"
            if rtype not in RECOMMENDED_RELATION_TYPES and not _SNAKE_CASE_RE.match(rtype):
                return {
                    "ok": False,
                    "project_id": pid,
                    "chapter_id": cid,
                    "reason": "invalid_relation_type",
                    "run_id": recorded.run_id,
                    "relation_type": rtype,
                }

            attrs, dropped = _filter_attributes(
                after.get("attributes"),
                allowed_keys=set(RELATION_ATTRIBUTES_SCHEMA_V1.keys()),
            )
            if dropped:
                warnings_extra.append(f"graph_auto_update:dropped_relation_attributes_keys:{sorted(set(dropped))}")
            after["attributes"] = attrs

    payload = MemoryUpdateV1Request(
        schema_version="memory_update_v1",
        idempotency_key=idem,
        title=str(parsed.data.get("title") or "Graph Auto Update (auto)").strip() or "Graph Auto Update (auto)",
        summary_md=str(parsed.data.get("summary_md") or "").strip() or None,
        ops=ops,
    )

    db2 = SessionLocal()
    try:
        chapter2 = db2.get(Chapter, cid)
        if chapter2 is None or str(getattr(chapter2, "project_id", "")) != pid:
            return {"ok": False, "project_id": pid, "chapter_id": cid, "reason": "chapter_not_found"}
        proposed = propose_chapter_memory_change_set(
            db=db2,
            request_id=req,
            actor_user_id=actor,
            chapter=chapter2,
            payload=payload,
        )
    except Exception as exc:
        return {
            "ok": False,
            "project_id": pid,
            "chapter_id": cid,
            "reason": "propose_failed",
            "run_id": recorded.run_id,
            "repair_run_id": repair_run_id,
            "error_type": type(exc).__name__,
        }
    finally:
        db2.close()

    return {
        "ok": True,
        "project_id": pid,
        "chapter_id": cid,
        "run_id": recorded.run_id,
        "repair_run_id": repair_run_id,
        "finish_reason": recorded.finish_reason,
        "warnings": [*warnings, *warnings_extra],
        **(proposed if isinstance(proposed, dict) else {"proposed": proposed}),
    }


def schedule_graph_auto_update_task(
    *,
    db: Session | None = None,
    project_id: str,
    actor_user_id: str | None,
    request_id: str | None,
    chapter_id: str,
    chapter_token: str | None,
    focus: str | None,
    reason: str,
) -> str | None:
    """
    Fail-soft scheduler: ensure/enqueue a ProjectTask(kind=graph_auto_update).
    """

    pid = str(project_id or "").strip()
    cid = str(chapter_id or "").strip()
    if not pid or not cid:
        return None

    token_norm = str(chapter_token or "").strip() or utc_now().isoformat().replace("+00:00", "Z")
    chapter_prefix = cid[:12]
    idempotency_key = f"graph_ai:ch:{chapter_prefix}:since:{token_norm}:v1"

    owns_session = db is None
    if db is None:
        db = SessionLocal()
    try:
        task = (
            db.execute(
                select(ProjectTask).where(
                    ProjectTask.project_id == pid,
                    ProjectTask.idempotency_key == idempotency_key,
                )
            )
            .scalars()
            .first()
        )

        created_task = False
        if task is None:
            created_task = True
            task = ProjectTask(
                id=new_id(),
                project_id=pid,
                actor_user_id=str(actor_user_id or "").strip() or None,
                kind=GRAPH_AUTO_UPDATE_KIND,
                status="queued",
                idempotency_key=idempotency_key,
                params_json=_compact_json_dumps(
                    {
                        "reason": str(reason or "").strip() or "dirty",
                        "request_id": (str(request_id or "").strip() or None),
                        "chapter_id": cid,
                        "chapter_token": token_norm,
                        "focus": (str(focus or "").strip() or None),
                        "change_set_idempotency_key": memory_update_changeset_key_from_task_idempotency_key(idempotency_key),
                        "triggered_at": utc_now().isoformat().replace("+00:00", "Z"),
                    }
                ),
                result_json=None,
                error_json=None,
            )
            db.add(task)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                task = (
                    db.execute(
                        select(ProjectTask).where(
                            ProjectTask.project_id == pid,
                            ProjectTask.idempotency_key == idempotency_key,
                        )
                    )
                    .scalars()
                    .first()
                )

        if task is None:
            return None

        return emit_and_enqueue_project_task(
            db,
            task=task,
            request_id=request_id,
            logger=logger,
            event_type="queued" if created_task else None,
            source="scheduler",
            payload={
                "reason": str(reason or "").strip() or "dirty",
                "request_id": request_id,
                "chapter_id": cid,
                "chapter_token": token_norm,
                "focus": (str(focus or "").strip() or None),
            },
        )
    finally:
        if owns_session:
            db.close()

