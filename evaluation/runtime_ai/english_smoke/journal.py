"""Small durable journal for the one authorized smoke run."""

from collections import Counter
from contextlib import closing
import json
import sqlite3

from ..english_answer.providers import Budget, BudgetLimit, Unsafe, digest
from ..provider import encoded


def check(ok, code):
    if not ok:
        raise Unsafe(code)


def initialize(root, binding):
    check(not root.exists(),"smoke_state_already_exists")
    root.mkdir()
    # Any interruption during initialization leaves the directory in place and blocks recreation.
    with closing(sqlite3.connect(root/"smoke.sqlite")) as db, db:
        db.execute("pragma synchronous=FULL")
        db.executescript("""
            create table binding (value text not null);
            create table cases (id text primary key, result text, sha text);
            create table dispatches (id integer primary key, case_id text not null references cases(id),
                phase text not null, caps text not null, endpoint text, payload text, reply text, receipt text);
            create unique index one_payload_per_case on dispatches(case_id,endpoint,payload);
        """)
        db.execute("insert into binding values (?)",(encoded(binding),))
    with (root/"initialized.json").open("x",encoding="utf-8") as stream:
        stream.write(encoded(binding))


def totals(db,case=None):
    used=Counter()
    query="select caps from dispatches"
    rows=db.execute(query) if case is None else db.execute(query+" where case_id=?",(case,))
    for (caps,) in rows:
        used.update(json.loads(caps))
    return used


def checked_open(root,binding,*,readonly=False):
    db_path=root/"smoke.sqlite"
    marker=root/"initialized.json"
    check(db_path.is_file() and marker.is_file() and marker.read_text(encoding="utf-8")==encoded(binding),
          "smoke_state_missing_or_binding_changed")
    db=sqlite3.connect(db_path.resolve().as_uri()+("?mode=ro" if readonly else "?mode=rw"),uri=True)
    try:
        check(db.execute("pragma quick_check").fetchall()==[("ok",)] and
              db.execute("select value from binding").fetchall()==[(encoded(binding),)],
              "smoke_journal_integrity_failed")
        return db
    except BaseException:
        db.close()
        raise


def validate(db,manifest,*,review=False):
    expected=[row["id"] for row in manifest["cases"]]
    existing=db.execute("select id,result,sha from cases order by rowid").fetchall()
    check([r[0] for r in existing]==expected[:len(existing)],"smoke_case_order_changed")
    for case,result,hashed in existing:
        if review and result is None and case==existing[-1][0]:
            continue
        check(result is not None,"smoke_case_unfinished_needs_reconciliation")
        check(digest(json.loads(result))==hashed,"smoke_terminal_receipt_corrupt")
    used=totals(db)
    check(all(k in manifest["limits_total"] and 0<=n<=manifest["limits_total"][k] for k,n in used.items()),
          "smoke_aggregate_accounting_corrupt")
    for case,_,_ in existing:
        check(all(k in manifest["limits_case"] and 0<=n<=manifest["limits_case"][k] for k,n in totals(db,case).items()),
              "smoke_case_accounting_corrupt")
    for case,phase,caps,endpoint,payload,reply,raw in db.execute("select case_id,phase,caps,endpoint,payload,reply,receipt from dispatches"):
        if review and existing and case==existing[-1][0] and existing[-1][1] is None:
            # Inspect prior completed cases and total reservations without deeming an interrupted attempt reconciled.
            continue
        check(case in expected and raw and json.loads(raw)["status"] not in ("reserved","unreconciled"),
              "smoke_dispatch_needs_reconciliation")
        receipt=json.loads(raw)
        check(receipt["phase"]==phase and receipt["reserved"]==json.loads(caps),"smoke_reservation_corrupt")
        if endpoint:
            check(payload and digest(json.loads(payload))==receipt.get("payload_sha256"),"smoke_payload_corrupt")
            if receipt["status"]=="accounted":
                check(reply and digest(json.loads(reply))==receipt.get("response_sha256"),"smoke_reply_corrupt")
    return {case for case,result,_ in existing if result is not None}


class DurableBudget(Budget):
    def __init__(self,db,case,manifest):
        super().__init__(limits=manifest["limits_case"])
        self.db,self.case,self.aggregate=db,case,manifest["limits_total"]
        self.rows=[]

    def reserve(self,phase,**counts):
        self.db.execute("begin immediate")
        with self.db:
            used,case_used=totals(self.db),totals(self.db,self.case)
            if any(type(n) is not int or n<0 or n+used[k]>self.aggregate.get(k,0)
                   or n+case_used[k]>self.limits.get(k,0) for k,n in counts.items()):
                raise BudgetLimit("smoke_durable_budget_exhausted")
            receipt=super().reserve(phase,**counts)
            row=self.db.execute("insert into dispatches(case_id,phase,caps) values (?,?,?)",
                                (self.case,phase,encoded(counts))).lastrowid
        self.rows.append((row,receipt))
        return receipt

    def transport(self,send):
        def bound(endpoint,payload):
            row,receipt=self.rows[-1]
            check(receipt["phase"]!="observation" and receipt["status"]=="reserved","smoke_dispatch_without_reservation")
            try:
                with self.db:
                    updated=self.db.execute("update dispatches set endpoint=?,payload=? where id=? and endpoint is null",
                                            (endpoint,encoded(payload),row)).rowcount
                    check(updated==1,"smoke_dispatched_reservation_reused")
            except sqlite3.IntegrityError:
                raise Unsafe("smoke_duplicate_payload_blocked") from None
            response=send(endpoint,payload)
            with self.db:
                self.db.execute("update dispatches set reply=? where id=? and reply is null",(encoded(response),row))
            return response
        return bound

    def sync(self):
        with self.db:
            self.db.executemany("update dispatches set receipt=? where id=?",
                                [(encoded(r),row) for row,r in self.rows])


def run_cases(db,manifest,run_one,gate=lambda:None):
    done=validate(db,manifest)
    for item in manifest["cases"]:
        if item["id"] in done:
            continue
        gate()
        with db:
            db.execute("insert into cases(id) values (?)",(item["id"],))
        budget=DurableBudget(db,item["id"],manifest)
        try:
            result=run_one(item,budget)
        finally:
            budget.sync()
        with db:
            db.execute("update cases set result=?,sha=? where id=?",
                       (encoded(result),digest(result),item["id"]))
        validate(db,manifest)
