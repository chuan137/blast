"""The staging audit API after a failed promote: what the next audit may still write."""
import pytest

from audit_fakes import audit_home, fake_claude, staged_status  # noqa: F401
from blast import BlastEngine, EmbeddingUnavailable
from fakes import FakeEmbedder
from test_staging_api import (_api, official_of, promote_body, promote_path, review, set_status, stage,
                              world)  # noqa: F401

pytestmark = pytest.mark.feature


class OnceEmbedder(FakeEmbedder):
    """Works until ``left`` encodes are used up, like an embed service that goes away."""

    left = None

    def encode(self, texts):
        if self.left is not None:
            if not self.left:
                raise EmbeddingUnavailable("the embed service went away")
            self.left -= 1
        return super().encode(texts)


def test_a_promote_embeds_once_so_a_service_that_goes_away_leaves_nothing_behind(world, start_server):
    embedder = OnceEmbedder()
    srv = start_server(embedder)
    cid = stage(world)
    embedder.left = 1

    code, res = _api(srv, promote_path(), promote_body(cid))

    assert code == 200, res
    assert staged_status(world.home, cid) == "promoted"
    assert len(official_of(world.home, cid)) == 1


def failed_promote(world, srv, monkeypatch, cid, before):
    """A promote that is logged and dies before the memory is written."""
    def dies(*args, **kwargs):
        raise RuntimeError("process died before the memory")

    with monkeypatch.context() as m:
        m.setattr(BlastEngine, "push_memory", dies)
        assert _api(srv, promote_path(), promote_body(cid, status=before))[0] == 500


@pytest.mark.parametrize("before", ["pending", "held", "dropped"])
def test_a_drop_made_after_a_failed_promote_survives_the_next_audit(world, start_server, monkeypatch, before):
    srv = start_server(FakeEmbedder())
    cid = stage(world)
    set_status(world.home, cid, before)
    failed_promote(world, srv, monkeypatch, cid, before)
    set_status(world.home, cid, "dropped")  # as `blast mem staging drop` does: the log does not see it

    review(world)

    assert staged_status(world.home, cid) == "dropped"
    assert official_of(world.home, cid) == []


@pytest.mark.parametrize("before", ["pending", "dropped"])
def test_the_next_audit_finishes_a_failed_promote_nobody_decided_since(world, start_server, monkeypatch, before):
    srv = start_server(FakeEmbedder())
    cid = stage(world)
    set_status(world.home, cid, before)
    failed_promote(world, srv, monkeypatch, cid, before)

    review(world)

    assert staged_status(world.home, cid) == "promoted"
    assert len(official_of(world.home, cid)) == 1
