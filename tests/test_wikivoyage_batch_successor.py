import base64
from contextlib import closing
from datetime import date
import json

import numpy as np
import pytest

from evaluation.batch_embedding import execution as e, planner as p, successor as s
from evaluation.corpus_pilot.source import save_json
from test_wikivoyage_batch_embedding import Fake, setup, success


def reply_bytes(response):
    return p.canonical(response)+b"\n"


def norm_payload(magnitude):
    vector = np.zeros(p.DIM,dtype="<f4")
    vector[27] = magnitude
    return base64.b64encode(vector.tobytes()).decode()


def test_norm_gates_and_independent_post_validation(monkeypatch):
    stats = e.NormStatistics()
    vector = e.embedding(norm_payload(0.999417462),statistics=stats)
    assert vector.dtype==np.dtype("<f4") and vector[27]==1
    assert stats.raw["max_deviation"]>2e-5 and stats.stored["max_deviation"]<=2e-6
    for invalid in (0,1.002,np.nan,np.inf):
        with pytest.raises(ValueError,match="norm"):
            e.embedding(norm_payload(invalid),statistics=e.NormStatistics())
    with pytest.raises(ValueError,match="Base64"):
        e.embedding([1.0]*p.DIM,statistics=e.NormStatistics())
    with pytest.raises(ValueError):
        e.embedding("!bad!",statistics=e.NormStatistics())
    real = np.linalg.norm
    monkeypatch.setattr(np.linalg,"norm",lambda x: 1.00001 if x[27]==1 else real(x))
    with pytest.raises(ValueError,match="post-normalization"):
        e.embedding(norm_payload(.9998),statistics=e.NormStatistics())


@pytest.fixture
def successor_state(setup):
    root,plan,old = setup
    mock = Fake(root,plan)
    rows = e.validated_requests(p.PLAN/"jobs/smoke-001",plan["jobs"][0])
    mock.files["file-output"] = b"".join(reply_bytes(success(cid,entries)) for cid,entries in reversed(list(rows.items())))
    with closing(e.connect(root,plan,initialize=True)) as db:
        e.submit(db,root,"smoke-001",plan,old["smoke"],lambda:mock)
        base = mock.status("batch_mock")
        mock.status = lambda _: base | dict(request_counts=dict(total=2,completed=2,failed=0),error_file_id=None)
        e.poll(db,e.load_job(db,"smoke-001"),plan,mock)
        e.fetch(db,root,e.load_job(db,"smoke-001"),mock)
        e.import_job(db,root,e.load_job(db,"smoke-001"))
    manifest = dict(original_manifest_sha256=p.digest(p.PLAN/"execution_manifest.json"),
                    work_caps=p.caps(plan["jobs"][1:]),limits=plan["limits"])
    digest = "successor-pin"
    approval = root/"full-v2.json"
    save_json(approval,s.approval_template(manifest,digest)|{"owner_approved":True,
        "account_checks_confirmed":True,"account_queued_tokens":100,"price_verified_on":date.today().isoformat()})
    return root,plan,manifest,digest,approval,old


class FullFake(Fake):
    def create(self,file,metadata):
        return super().create(file,metadata) | {"id":"batch_full"}

    def status(self,ident):
        return super().status(ident) | dict(id=ident,
            request_counts=dict(total=1,completed=1,failed=0),error_file_id=None)


def test_successor_gate_and_duplicate_input_stop(successor_state):
    root,plan,manifest,digest,approval,old = successor_state
    old_sha = p.digest(old["smoke"])
    with closing(e.connect(root,plan)) as db:
        forbid = lambda:pytest.fail("Transport reached")
        for wrong in (old["full"],None):
            with pytest.raises(ValueError,match="approval"):
                s.advance(db,root,plan,manifest,digest,wrong,transport_factory=forbid)
        with pytest.raises(ValueError,match="binding"):
            s.advance(db,root,plan,manifest,"changed",approval,transport_factory=forbid)
        row = e.load_job(db,"full-001")
        full = e.validated_requests(e.folder_for(root,row),json.loads(row["detail"]))
        key = next(iter(full.values()))[0]["key"]
        with db:
            db.execute("insert into vectors values (?,'fake','shard',0)",[key])
        with pytest.raises(ValueError,match="already imported"):
            s.advance(db,root,plan,manifest,digest,approval,transport_factory=forbid)
        assert db.execute("select count(*) from reservations").fetchone()[0]==1
    assert p.digest(old["smoke"])==old_sha


def test_successor_queued_tokens_and_ambiguous_upload(successor_state):
    root,plan,manifest,digest,approval,_ = successor_state
    mock = FullFake(root,plan,fail="upload")
    signed = p.read(approval)
    with closing(e.connect(root,plan)) as db:
        save_json(approval,signed|{"account_queued_tokens":1})
        with pytest.raises(ValueError,match="queued-token"):
            s.advance(db,root,plan,manifest,digest,approval,transport_factory=lambda:mock)
        assert mock.uploads==0 and db.execute("select count(*) from reservations").fetchone()[0]==1
        save_json(approval,signed)
        with pytest.raises(OSError,match="unknown"):
            s.advance(db,root,plan,manifest,digest,approval,transport_factory=lambda:mock)
    with closing(e.connect(root,plan)) as db:
        with pytest.raises(ValueError,match="Ambiguous"):
            s.advance(db,root,plan,manifest,digest,approval,transport_factory=lambda:mock)
        assert s.advance(db,root,plan,manifest,digest,approval,remote_id="file-input",
                         transport_factory=lambda:mock)["stage"]=="uploaded"
        assert s.advance(db,root,plan,manifest,digest,approval,transport_factory=lambda:mock)["stage"]=="submitted"
        assert mock.uploads==1 and mock.submissions==1


@pytest.mark.parametrize("bad",[False,True])
def test_full_continuation_and_raw_failure(successor_state,bad):
    root,plan,manifest,digest,approval,old = successor_state
    mock = FullFake(root,plan)
    spec = plan["jobs"][1]
    full = e.validated_requests(p.PLAN/"jobs/full-001",spec)
    cid,entries = next(iter(full.items()))
    output = success(cid,entries)
    output["response"]["body"]["data"][0]["embedding"] = norm_payload(1.002 if bad else 1.00058925)
    mock.files["file-output"] = reply_bytes(output)
    for expected in ("submitted","terminal","downloaded"):
        # Opening a fresh connection at each step simulates a restart.
        with closing(e.connect(root,plan)) as db:
            result = s.advance(db,root,plan,manifest,digest,approval,transport_factory=lambda:mock)
            assert result["stage"]==expected
    with closing(e.connect(root,plan)) as db:
        if bad:
            with pytest.raises(ValueError,match="norm"):
                s.advance(db,root,plan,manifest,digest,approval,transport_factory=lambda:mock)
            failure = p.read(root/"validation_failures/full-001.json")
            assert failure["norm_statistics"]["raw"]["max_deviation"]>.001
            assert not (root/"vectors/full-001").exists()
            assert e.load_job(db,"full-001")["state"]=="downloaded"
            with pytest.raises(ValueError,match="failed validation"):
                s.advance(db,root,plan,manifest,digest,approval,transport_factory=lambda:mock)
        else:
            assert s.advance(db,root,plan,manifest,digest,approval,transport_factory=lambda:mock)["stage"]=="imported"
            raw = p.read(root/"vectors/full-001/receipt.json")
            assert raw["norm_statistics"]["raw"]["count"]==2 and raw["successor_sha256"]==digest
            assert e.validate_store(db,root,plan)["missing_new_vectors"]==0
            assert s.advance(db,root,plan,manifest,digest,approval,transport_factory=lambda:mock)["stage"]=="complete"
        assert mock.uploads==mock.submissions==1
        assert db.execute("select sum(tokens) from reservations").fetchone()[0]==36
