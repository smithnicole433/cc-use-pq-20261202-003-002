"""登记机构、人员资格和车辆认证，区分有效期与已停用状态。"""

import json

from ..contract import (
    EQUIPMENT, ORG_ROLES, ORG_TYPES, boolean, clash, deny, equipment, identifier, interval,
    missing, obj, reject, selection, text,
)
from ..evidence import ledger

MAX_CERTIFICATE_PERIOD = 370 * 86_400
MAX_ROSTER_GROUP = 100


def find(cx, table, code):
    if table not in {"employers", "workers", "vehicles", "worker_certificates", "vehicle_certificates", "badges"}:
        raise ValueError("不支持的名册集合")
    row = cx.execute(f"SELECT * FROM {table} WHERE code=?", (code,)).fetchone()
    if row is None:
        missing()
    return row


def unique(cx, table, code):
    if cx.execute(f"SELECT 1 FROM {table} WHERE code=?", (code,)).fetchone():
        clash("roster_conflict", "名册编号已使用")


def employer(cx, code, *, kinds=None, active=True):
    row = find(cx, "employers", code)
    if active and not row["active"]:
        deny("机构已停用")
    if kinds is not None and row["kind"] not in kinds:
        deny("机构类型与业务要求不符")
    return row


def register_employer(cx, now, data):
    obj(data, required=("code", "label", "kind", "region"))
    code = identifier(data["code"], "机构编号")
    label = text(data["label"], "机构名称")
    kind = selection(data["kind"], ORG_TYPES, "机构类型")
    region = identifier(data["region"], "服务区域")
    unique(cx, "employers", code)
    cx.execute(
        "INSERT INTO employers(code,label,kind,region) VALUES(?,?,?,?)",
        (code, label, kind, region),
    )
    ledger.append(cx, now, "employer_added", "registry", code, audience=(code,), facts={"kind": kind})
    return code


def register_worker(cx, now, data):
    obj(data, required=("code", "employer", "display", "role"))
    code = identifier(data["code"], "人员编号")
    company = employer(cx, identifier(data["employer"], "机构编号"))
    role = selection(data["role"], ORG_ROLES[company["kind"]], "岗位")
    label = text(data["display"], "名册显示名")
    unique(cx, "workers", code)
    cx.execute(
        "INSERT INTO workers(code,employer,display,role) VALUES(?,?,?,?)",
        (code, company["code"], label, role),
    )
    ledger.append(cx, now, "worker_added", "registry", code, audience=(company["code"],), facts={"role": role})
    return code


def register_vehicle(cx, now, data):
    obj(data, required=("code", "carrier", "label", "capabilities"))
    code = identifier(data["code"], "车辆编号")
    org = employer(cx, identifier(data["carrier"], "承运机构"), kinds={"carrier"})
    label = text(data["label"], "车辆名称")
    capabilities = equipment(data["capabilities"])
    unique(cx, "vehicles", code)
    encoded = json.dumps(capabilities, ensure_ascii=False)
    cx.execute(
        "INSERT INTO vehicles(code,carrier,label,capabilities) VALUES(?,?,?,?)",
        (code, org["code"], label, encoded),
    )
    ledger.append(cx, now, "vehicle_added", "registry", code, audience=(org["code"],),
                  facts={"equipment": capabilities})
    return code


def certificate_table(kind):
    if kind == "worker":
        return "worker_certificates", "worker", "workers", "employer"
    if kind == "vehicle":
        return "vehicle_certificates", "vehicle", "vehicles", "carrier"
    reject("certificate_type", "资格类型不支持")


def register_certificate(cx, now, data, kind):
    table, key, subjects, org_key = certificate_table(kind)
    obj(data, required=("code", key, "start", "finish"))
    code = identifier(data["code"], "资格编号")
    subject = find(cx, subjects, identifier(data[key], "资格主体"))
    start, finish = interval(data, "start", "finish", maximum=MAX_CERTIFICATE_PERIOD)
    unique(cx, table, code)
    overlap = cx.execute(
        f"""SELECT 1 FROM {table} WHERE {key}=? AND revoked IS NULL
            AND start<? AND finish>? LIMIT 1""",
        (subject["code"], finish, start),
    ).fetchone()
    if overlap:
        clash("certificate_overlap", "同一主体有覆盖该时段的未撤销资格")
    cx.execute(
        f"INSERT INTO {table}(code,{key},start,finish,issued_at) VALUES(?,?,?,?,?)",
        (code, subject["code"], start, finish, now),
    )
    ledger.append(cx, now, "certificate_added", "registry", code, audience=(subject[org_key],),
                  facts={"type": kind, "subject": subject["code"], "start": start, "finish": finish})
    return code


def import_roster(cx, now, data):
    groups = {
        "employers": register_employer,
        "workers": register_worker,
        "vehicles": register_vehicle,
        "worker_certificates": lambda conn, at, item: register_certificate(conn, at, item, "worker"),
        "vehicle_certificates": lambda conn, at, item: register_certificate(conn, at, item, "vehicle"),
    }
    obj(data, optional=groups)
    if not data or not any(data.values()):
        reject("empty_manifest", "本次未提供名册项目")
    for key, values in data.items():
        if not isinstance(values, list) or len(values) > MAX_ROSTER_GROUP:
            reject("manifest_limit", f"{key} 必须是至多 {MAX_ROSTER_GROUP} 项的数组")
    result = {}
    for key, action in groups.items():
        if key in data:
            result[key] = [action(cx, now, item) for item in data[key]]
    return result


def current_certificate(cx, kind, subject, at, *, until=None):
    table, key, _, _ = certificate_table(kind)
    end = at if until is None else until
    comparator = ">" if until is None else ">="
    return cx.execute(
        f"""SELECT * FROM {table} WHERE {key}=? AND revoked IS NULL AND start<=?
            AND finish{comparator}? ORDER BY start DESC LIMIT 1""",
        (subject, at, end),
    ).fetchone()


def held_certificate(cx, kind, code, subject, now):
    table, key, _, _ = certificate_table(kind)
    return cx.execute(
        f"""SELECT * FROM {table} WHERE code=? AND {key}=? AND revoked IS NULL
            AND start<=? AND finish>?""",
        (code, subject, now, now),
    ).fetchone()


def worker_at(cx, code, now):
    return cx.execute(
        """SELECT w.*,e.active AS employer_active
           FROM workers w JOIN employers e ON w.employer=e.code WHERE w.code=?""",
        (code,),
    ).fetchone()


def active_worker(row):
    return bool(row and row["enabled"] and row["employer_active"])


def operational_worker(cx, code, role, at, until):
    row = worker_at(cx, code, at)
    if not active_worker(row) or row["role"] != role:
        deny("指定人员岗位或登记状态无法承担此操作")
    certificate = current_certificate(cx, "worker", code, at, until=until)
    if certificate is None:
        clash("worker_unqualified", "名册上没有覆盖转运区间的人员资格")
    return row, certificate


def operational_vehicle(cx, code, expected_org, at, until, required):
    vehicle = find(cx, "vehicles", code)
    if not vehicle["enabled"] or vehicle["carrier"] != expected_org:
        deny("车辆不属于当前承运机构或已停用")
    if not set(required).issubset(json.loads(vehicle["capabilities"])) or not set(required).issubset(EQUIPMENT):
        clash("equipment_missing", "车辆已登记装备未覆盖申请要求")
    certificate = current_certificate(cx, "vehicle", code, at, until=until)
    if certificate is None:
        clash("vehicle_unqualified", "车辆资格未覆盖转运区间")
    return vehicle, certificate


def set_enabled(cx, now, kind, code, enabled):
    boolean(enabled, "启用状态")
    tables = {"employer": ("employers", "active"), "worker": ("workers", "enabled"),
              "vehicle": ("vehicles", "enabled")}
    if kind not in tables:
        reject("status_type", "状态对象不支持")
    table, column = tables[kind]
    row = find(cx, table, identifier(code))
    if bool(row[column]) == enabled:
        return {"changed": False, "code": code, "enabled": enabled}
    if kind != "employer":
        owner = row["employer"] if kind == "worker" else row["carrier"]
        if enabled:
            employer(cx, owner)
        cx.execute(f"UPDATE {table} SET {column}=?,epoch=epoch+1 WHERE code=?", (int(enabled), code))
    else:
        owner = code
        cx.execute(f"UPDATE {table} SET {column}=? WHERE code=?", (int(enabled), code))
        if not enabled:
            cx.execute("UPDATE workers SET epoch=epoch+1 WHERE employer=?", (code,))
            cx.execute("UPDATE vehicles SET epoch=epoch+1 WHERE carrier=?", (code,))
    ledger.append(cx, now, "roster_status", "registry", code, audience=(owner,),
                  facts={"kind": kind, "enabled": enabled})
    return {"changed": True, "code": code, "enabled": enabled}


def withdraw_certificate(cx, now, kind, code):
    table, key, subject_table, org_key = certificate_table(kind)
    row = find(cx, table, identifier(code, "资格编号"))
    holder = find(cx, subject_table, row[key])
    if row["revoked"] is None:
        cx.execute(f"UPDATE {table} SET revoked=? WHERE code=?", (now, code))
        ledger.append(cx, now, "certificate_withdrawn", "registry", code, audience=(holder[org_key],),
                      facts={"kind": kind})
    return {"changed": row["revoked"] is None, "certificate": code, "holder": holder["code"]}
