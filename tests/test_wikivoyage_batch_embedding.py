from contextlib import closing
from datetime import date
import base64
from hashlib import sha256
import json

import numpy as np
import pytest

from evaluation.batch_embedding import execution as e, planner as p
from evaluation.chunking_readiness.embedding_r3.storage import execution_lock
from evaluation.chunking_readiness.embedding_r3.adapters import Blocked
from evaluation.corpus_pilot.source import save_json


def records(count):
    for n in range(count):
        text = f"Historic site {n} Café 日本"
        yield p.input_key(p.MODEL_PIN,"document",text),text,6,sha256(text.encode()).hexdigest()


@pytest.fixture
def setup(tmp_path,monkeypatch):
    plan_dir = tmp_path/"plan"
    jobs = plan_dir/"jobs"
    jobs.mkdir(parents=True)
    limits = p.LIMITS | {"request_inputs":2}
    smoke = p.stage_jobs(jobs,records(4),"smoke",limits=limits)
    full = p.stage_jobs(jobs,iter(list(records(6))[4:]),"full")
    plan = dict(jobs=smoke+full,smoke_caps=p.caps(smoke),caps=p.caps(smoke+full),limits=limits)
    save_json(plan_dir/"execution_manifest.json",plan)
    monkeypatch.setattr(p,"PLAN",plan_dir)
    monkeypatch.setattr(e,"resource_gate",lambda root:None)
    root = tmp_path/"execution"
    root.mkdir()
    approvals = {}
    for scope in ("smoke","full"):
        path = tmp_path/f"{scope}.json"
        save_json(path,p.approval(plan_dir,plan,scope)|{"owner_approved":True,
            "account_checks_confirmed":True,"account_queued_tokens":100,"price_verified_on":date.today().isoformat()})
        approvals[scope] = path
    return root,plan,approvals


class Fake:
    def __init__(self,root,plan,*,status="completed",fail=""):
        self.root,self.plan,self.status_value,self.fail = root,plan,status,fail
        self.uploads = self.submissions = 0
        self.files = {}

    def close(self):
        pass

    def upload(self,path,name):
        self.uploads += 1
        self.files["file-input"] = path.read_bytes()
        self.file = dict(id="file-input",filename=name,purpose="batch",bytes=path.stat().st_size)
        if self.fail=="upload":
            raise OSError("upload outcome unknown")
        return self.file

    def get_file(self,identity):
        return self.file

    def create(self,file,metadata):
        self.submissions += 1
        self.batch = dict(id="batch_mock",input_file_id=file,endpoint=p.ENDPOINT,
                          metadata=metadata,completion_window="24h")
        if self.fail=="submit":
            raise OSError("submission outcome unknown")
        return self.batch

    def status(self,identity):
        counts = dict(total=2,completed=1,failed=int(self.status_value=="completed"))
        return self.batch | dict(status=self.status_value,request_counts=counts,
                                 output_file_id="file-output",error_file_id="file-error" if counts["failed"] else None)

    def download(self,identity,handle):
        handle.write(self.files[identity])


def success(cid, entries):
    vec = np.zeros(p.DIM,dtype="<f4")
    vec[2] = 1
    payload = base64.b64encode(vec.tobytes()).decode()
    return dict(custom_id=cid,error=None,response=dict(status_code=200,body=dict(model=p.MODEL,
        usage={"prompt_tokens":sum(x["tokens"] for x in entries)},
        data=[dict(index=i,embedding=payload) for i in reversed(range(len(entries)))])))


def test_smoke_input_norm_recovery_preserves_float32_and_rejects_bad_vectors():
    # Same magnitude of pre-normalization deviation as the verified smoke responses.
    vector = np.zeros(p.DIM,dtype="<f4")
    vector[7] = np.float32(1.00058925)
    payload = base64.b64encode(vector.tobytes()).decode()
    with pytest.raises(ValueError,match="norm"):
        e.embedding(payload)
    recovered = e.embedding(payload,norm_tolerance=e.SMOKE_RECOVERY_NORM_TOLERANCE)
    assert recovered.dtype==np.dtype("<f4") and recovered.shape==(p.DIM,)
    assert recovered[7]==1 and np.linalg.norm(recovered.astype(np.float64))==1
    for invalid in (0,1.002,np.inf,np.nan):
        vector[7] = invalid
        with pytest.raises(ValueError,match="norm"):
            e.embedding(base64.b64encode(vector.tobytes()).decode(),norm_tolerance=e.SMOKE_RECOVERY_NORM_TOLERANCE)
    with pytest.raises(ValueError,match="byte length"):
        e.embedding(base64.b64encode(vector[:-1].tobytes()).decode(),norm_tolerance=e.SMOKE_RECOVERY_NORM_TOLERANCE)


def test_deterministic_requests_and_limits(tmp_path):
    for n in ("a","b"):
        (tmp_path/n).mkdir()
    limits = p.LIMITS | dict(request_inputs=2,request_tokens=12,job_inputs=3)
    a = p.stage_jobs(tmp_path/"a",records(5),"smoke",limits=limits)
    b = p.stage_jobs(tmp_path/"b",records(5),"smoke",limits=limits)
    assert a==b and [j["inputs"] for j in a]==[2,3]
    keys = set()
    for j in a:
        values = e.validated_requests(tmp_path/"a"/j["job"],j)
        assert not keys & values.keys()
        keys.update(values)
    with pytest.raises(ValueError):
        p.stage_jobs(tmp_path/"b",records(1),"x",limits=limits|{"request_tokens":5})


@pytest.mark.parametrize("status",["completed","expired","cancelled"])
def test_partial_import_retry_and_resume(setup,status):
    root,plan,approvals = setup
    job = "smoke-001"
    mock = Fake(root,plan,status=status)
    spec = plan["jobs"][0]
    given = e.validated_requests(p.PLAN/"jobs"/job,spec)
    first,second = given
    mock.files["file-output"] = p.canonical(success(second,given[second]))+b"\n"
    mock.files["file-error"] = p.canonical(dict(custom_id=first,error={"code":"failed"},response=None))+b"\n"
    with closing(e.connect(root,plan,initialize=True)) as db:
        e.submit(db,root,job,plan,approvals["smoke"],lambda:mock)
    with closing(e.connect(root,plan)) as db:
        e.poll(db,e.load_job(db,job),plan,mock)
        e.fetch(db,root,e.load_job(db,job),mock)
        result = e.import_job(db,root,e.load_job(db,job))
        assert result["successful_inputs"]==2 and result["failed_requests"]==[first]
        assert e.validate_store(db,root,plan)["missing_new_vectors"]==4
        retry = e.retry(db,root,e.load_job(db,job))
        assert e.retry(db,root,e.load_job(db,job))==retry
        row = e.load_job(db,retry)
        replay = e.validated_requests(e.folder_for(root,row),json.loads(row["detail"]))
        assert set(item["key"] for items in replay.values() for item in items)=={i["key"] for i in given[first]}
        with pytest.raises(ValueError,match="complete smoke"):
            e.submit(db,root,"full-001",plan,approvals["full"],lambda:mock)
        path = next((root/"vectors"/job).glob("shard-*/vectors.npy"))
        path.write_bytes(path.read_bytes()[:-1])
        with pytest.raises(ValueError,match="fingerprint"):
            e.validate_store(db,root,plan)


@pytest.mark.parametrize("step",["upload","submit"])
def test_ambiguous_operations_are_never_repeated(setup,step):
    root,plan,approvals = setup
    mock = Fake(root,plan,fail=step)
    with closing(e.connect(root,plan,initialize=True)) as db:
        with pytest.raises(OSError):
            e.submit(db,root,"smoke-001",plan,approvals["smoke"],lambda:mock)
    with closing(e.connect(root,plan)) as db:
        with pytest.raises(ValueError,match="ambiguous"):
            e.submit(db,root,"smoke-001",plan,approvals["smoke"],lambda:mock)
        assert mock.uploads==1 and mock.submissions==int(step=="submit")
        row = e.load_job(db,"smoke-001")
        e.reconcile(db,row,plan,"file-input" if step=="upload" else "batch_mock",mock)
        assert e.load_job(db,row["id"])["state"]==("uploaded" if step=="upload" else "submitted")
        assert db.execute("select count(*) from reservations").fetchone()[0]==1


def test_approval_budget_and_lock(setup):
    root,plan,approvals = setup
    assert p.input_key(p.MODEL_PIN,"query","x")!=p.input_key(p.MODEL_PIN,"document","x")
    with closing(e.connect(root,plan,initialize=True)) as db:
        mock = lambda:pytest.fail("transport reached")
        path = root/"unsigned.json"
        save_json(path,p.approval(p.PLAN,plan,"smoke"))
        with pytest.raises(ValueError,match="Approval"):
            e.submit(db,root,"smoke-001",plan,path,mock)
        row = e.load_job(db,"smoke-001")
        spec = json.loads(row["detail"])
        with pytest.raises(ValueError,match="budget"):
            e.reserve(db,row,spec,plan | {"caps":plan["caps"]|{"tokens":1}},
                      p.read(approvals["smoke"]),"digest")
        assert db.execute("select count(*) from reservations").fetchone()[0]==0
    with execution_lock(root/"execution-lock.sqlite"):
        with pytest.raises(Blocked):
            with execution_lock(root/"execution-lock.sqlite"):
                pytest.fail("second worker acquired lock")


def test_smoke_completion_carries_into_full_budget(setup):
    root,plan,approvals = setup
    job = "smoke-001"
    mock = Fake(root,plan)
    given = e.validated_requests(p.PLAN/"jobs"/job,plan["jobs"][0])
    mock.files["file-output"] = b"".join(p.canonical(success(cid,given[cid]))+b"\n" for cid in reversed(given))
    with closing(e.connect(root,plan,initialize=True)) as db:
        e.submit(db,root,job,plan,approvals["smoke"],lambda:mock)
        base = mock.status("batch_mock")
        mock.status = lambda ident:base | {"request_counts":{"total":2,"completed":2,"failed":0},"error_file_id":None}
        e.poll(db,e.load_job(db,job),plan,mock)
        e.fetch(db,root,e.load_job(db,job),mock)
        e.import_job(db,root,e.load_job(db,job))
        row = e.load_job(db,"full-001")
        e.reserve(db,row,json.loads(row["detail"]),plan,p.read(approvals["full"]),"approved")
        summary = e.validate_store(db,root,plan)
        assert summary["missing_new_vectors"]==2
        assert summary["reported_usage_tokens"]==24
        assert summary["reservations"]==dict(jobs=2,requests=3,tokens=36,nanodollars=360)


@pytest.mark.parametrize("defect",["duplicate","duplicate_index","wrong_model","nonfinite","base64","norm"])
def test_invalid_response_never_publishes(setup,defect):
    root,plan,approvals = setup
    job = "smoke-001"
    given = e.validated_requests(p.PLAN/"jobs"/job,plan["jobs"][0])
    first = next(iter(given))
    row = success(first,given[first])
    body = row["response"]["body"]
    data = body["data"]
    if defect=="duplicate_index":
        data[1]["index"] = data[0]["index"]
    elif defect=="wrong_model":
        body["model"]="different"
    elif defect in {"nonfinite","norm"}:
        data[0]["embedding"] = [float("nan") if defect=="nonfinite" else 0.0]*p.DIM
    elif defect=="base64":
        data[0]["embedding"]="bad:bytes"
    mock = Fake(root,plan)
    mock.files["file-output"] = (json.dumps(row).encode()+b"\n")*(2 if defect=="duplicate" else 1)
    mock.files["file-error"] = b""
    with closing(e.connect(root,plan,initialize=True)) as db:
        e.submit(db,root,job,plan,approvals["smoke"],lambda:mock)
        e.poll(db,e.load_job(db,job),plan,mock)
        e.fetch(db,root,e.load_job(db,job),mock)
        with pytest.raises(ValueError):
            e.import_job(db,root,e.load_job(db,job))
        assert not (root/"vectors"/job).exists()
        assert e.load_job(db,job)["state"]=="downloaded"
