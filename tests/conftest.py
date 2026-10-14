import pytest

from blast import BlastEngine
from fakes import FakeEmbedder


@pytest.fixture
def embedder():
    return FakeEmbedder()


@pytest.fixture
def engine(tmp_path, embedder):
    return BlastEngine(root_dir=str(tmp_path), embedder=embedder)
