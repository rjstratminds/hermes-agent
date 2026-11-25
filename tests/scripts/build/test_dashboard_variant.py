"""The dashboard is an explicit, digest-bound composition of the requester source."""
import subprocess

import pytest
from scripts.build import dashboard_variant as variant


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args], text=True).strip()


def fixture_repo(tmp_path, monkeypatch):
    repo=tmp_path/"repo";repo.mkdir();git(repo,"init","--quiet")
    for rel in variant.OWNER_FILES:
        p=repo/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_text("upstream owner path\n")
    (repo/"subscription-guard.txt").write_text("subscription guard\n")
    git(repo,"add",".");git(repo,"commit","--quiet","-m","upstream fixture")
    monkeypatch.setattr(variant,"UPSTREAM",git(repo,"rev-parse","HEAD"))
    for rel in variant.OWNER_FILES:(repo/rel).write_text("required requester path\n")
    git(repo,"add",".");git(repo,"commit","--quiet","-m","requester fixture")
    return repo,git(repo,"rev-parse","HEAD")


def test_exact_variant_preserves_requester_and_shared_guards(tmp_path,monkeypatch):
    repo,commit=fixture_repo(tmp_path,monkeypatch)
    result=variant.derive(source=repo,out=tmp_path/"dashboard",repo=repo,source_commit=commit)
    assert not result["activation_authorized_by_this_file"]
    assert len(result["overrides"])==len(variant.OWNER_FILES)
    assert (tmp_path/"dashboard/subscription-guard.txt").read_text()=="subscription guard\n"
    for row in result["overrides"]:
        assert row["requester_sha256"]!=row["dashboard_sha256"]
        assert (repo/row["path"]).read_text()=="required requester path\n"
        assert (tmp_path/"dashboard"/row["path"]).read_text()=="upstream owner path\n"


def test_uncommitted_or_existing_destination_refused(tmp_path,monkeypatch):
    repo,commit=fixture_repo(tmp_path,monkeypatch)
    (repo/variant.OWNER_FILES[0]).write_text("unqualified change\n")
    with pytest.raises(ValueError,match="differs from committed"):
        variant.derive(source=repo,out=tmp_path/"dashboard",repo=repo,source_commit=commit)
    (tmp_path/"exists").mkdir()
    with pytest.raises(FileExistsError):
        variant.derive(source=repo,out=tmp_path/"exists",repo=repo,source_commit=commit)
