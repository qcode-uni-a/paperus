"""The migrations give the schema the models describe."""

import hashlib
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import procrastinate
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from paperus import page_layout
from paperus.models import Base, Chunk, Item, ItemChunk, User, Version
from tests.conftest import SERVER_DIR


@pytest.fixture(autouse=True)
def fresh_connections(engine: Engine) -> Iterator[None]:
    """Going down and up again makes the database's types anew: connections
    kept in the pool would know them by their old ids ("cache lookup failed
    for type" in the next test of this worker)."""
    yield
    engine.dispose()


def include_name(name: str | None, type_: str, parent_names: object) -> bool:
    """Procrastinate's tables are its own (as in migrations/env.py)."""
    return not (name or "").startswith("procrastinate")


def test_the_models_match_the_migrations(engine: Engine) -> None:
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"include_name": include_name, "compare_type": True}
        )
        assert compare_metadata(context, Base.metadata) == []


def test_0002_gives_papers_there_are_their_details(
    logged_in: TestClient, db: Session, database_url: str
) -> None:
    """An installation of 0.0.17 updated: its papers found by their title
    and abstract too."""
    ids = [
        uuid.UUID(
            logged_in.post("/api/items", json={"metadata": {"title": title}}).json()[
                "id"
            ]
        )
        for title in ("Rainfall records", "Snowfall records")
    ]
    item = db.get(Item, ids[1])
    assert item is not None
    item.abstract = "Daily depths."
    db.commit()
    db.close()
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    command.downgrade(config, "0001")
    command.upgrade(config, "head")

    texts = dict(
        db.execute(
            select(ItemChunk.item_id, Chunk.text).join(
                Chunk, Chunk.sha256 == ItemChunk.chunk_sha256
            )
        ).all()
    )
    assert [texts[i] for i in ids] == [
        "Rainfall records",
        "Snowfall records\n\nDaily depths.",
    ]


def test_0003_gives_papers_the_abstract_of_their_details(
    logged_in: TestClient, db: Session, database_url: str
) -> None:
    """An installation of 0.0.18 updated: a paper whose abstract came with
    its details (0002 took only those found for it) found by it too."""
    response = logged_in.post(
        "/api/items",
        json={
            "metadata": {
                "title": "Glacier retreat",
                "abstract": "<jats:p>Ice loss in the Alps.</jats:p>",
            }
        },
    )
    item_id = uuid.UUID(response.json()["id"])
    title_only = db.get(ItemChunk, item_id)
    assert title_only is not None
    db.merge(Chunk(sha256=b"\0" * 32, text="Glacier retreat"))
    title_only.chunk_sha256 = b"\0" * 32
    db.commit()
    db.close()
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    command.downgrade(config, "0002")
    command.upgrade(config, "head")

    text = db.scalar(
        select(Chunk.text)
        .join(ItemChunk, ItemChunk.chunk_sha256 == Chunk.sha256)
        .where(ItemChunk.item_id == item_id)
    )
    assert text == "Glacier retreat\n\nIce loss in the Alps."


def test_0012_gives_papers_their_first_author_and_journal(
    logged_in: TestClient, db: Session, database_url: str
) -> None:
    """An installation of 0.0.28 updated: its papers sorted by first author
    and journal, as the preferred version and the paper's edits have them."""

    def add(metadata: dict[str, object], kind: str = "preprint") -> str:
        response = logged_in.post(
            "/api/items", json={"metadata": metadata, "kind": kind}
        )
        assert response.status_code == 201, response.text
        return str(response.json()["id"])

    preprint = add(
        {"title": "Spin qubits", "author": [{"family": "Early", "given": "A."}]}
    )
    published = logged_in.post(
        f"/api/items/{preprint}/versions",
        json={
            "kind": "published",
            "metadata": {
                "title": "Spin qubits",
                "author": [{"literal": ""}, {"family": "Benito", "given": "Mónica"}],
                "container-title": ["Physical Review B"],
            },
        },
    )
    assert published.status_code == 201, published.text
    edited = add({"title": "Edited", "author": [{"family": "Wrong"}]})
    item = logged_in.get(f"/api/items/{edited}")
    response = logged_in.put(
        f"/api/items/{edited}/overrides",
        json={"author": [{"literal": "The Lab"}], "container-title": " Notes "},
        headers={"If-Match": item.headers["ETag"]},
    )
    assert response.status_code == 200, response.text
    bare = add({"title": "Bare"})
    db.close()
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    command.downgrade(config, "0011")
    command.upgrade(config, "head")

    rows = {
        str(row.id): (row.first_author, row.journal)
        for row in db.execute(select(Item.id, Item.first_author, Item.journal))
    }
    assert rows[preprint] == ("Benito, Mónica", "Physical Review B")
    assert rows[edited] == ("The Lab", "Notes")
    assert rows[bare] == (None, None)


def test_0014_labels_preprints_by_their_pdfs_arxiv_version(
    logged_in: TestClient, db: Session, database_url: str
) -> None:
    """An installation of 0.1.0 updated: a preprint whose PDF arXiv named
    with its version ("2401.12345v2.pdf") is that version ("v2")."""
    made = logged_in.post(
        "/api/items",
        json={
            "metadata": {"title": "Spin qubits"},
            "identifiers": [{"scheme": "arxiv", "value": "2401.12345"}],
        },
    )
    item_id = made.json()["id"]
    logged_in.post(
        f"/api/items/{item_id}/files",
        files={
            "upload": ("2401.12345v2.pdf", b"%PDF-1.7\nx\n%%EOF\n", "application/pdf")
        },
    )
    version = db.scalars(select(Version).where(Version.item_id == item_id)).one()
    version.label = None  # as before 0.1.1
    db.commit()
    db.close()
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    command.downgrade(config, "0013")
    command.upgrade(config, "head")

    assert (
        db.scalars(select(Version.label).where(Version.item_id == item_id)).one()
        == "v2"
    )


def test_0015_0017_move_waiting_lookups_to_their_queues(
    db: Session, database_url: str
) -> None:
    """An installation of 0.1.0 updated with lookups waiting behind files to
    read: they move to "lookup" (0015), then to their service's queue
    (0017); the files stay, as do lookups running."""
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    command.downgrade(config, "0014")
    rows = [
        ("paperus:find_item_references", "todo"),
        ("paperus:find_new_published_versions", "todo"),
        ("paperus:look_up_authors", "todo"),
        ("paperus:fetch_open_access", "doing"),
        ("paperus:extract_text", "todo"),
    ]
    ids = [
        db.execute(
            text(
                "INSERT INTO procrastinate_jobs (queue_name, task_name, status,"
                " args) VALUES ('text', :task, :status, '{}') RETURNING id"
            ),
            {"task": task, "status": status},
        ).scalar_one()
        for task, status in rows
    ]
    db.commit()
    db.close()
    command.upgrade(config, "head")

    queues = [
        db.execute(
            text("SELECT queue_name FROM procrastinate_jobs WHERE id = :id"),
            {"id": job_id},
        ).scalar_one()
        for job_id in ids
    ]
    assert queues == ["crossref", "arxiv", "openalex", "text", "text"]
    # And back.
    db.close()
    command.downgrade(config, "0016")
    queues = [
        db.execute(
            text("SELECT queue_name FROM procrastinate_jobs WHERE id = :id"),
            {"id": job_id},
        ).scalar_one()
        for job_id in ids
    ]
    assert queues == ["lookup", "lookup", "lookup", "text", "text"]
    db.close()
    command.upgrade(config, "head")
    db.execute(
        text("DELETE FROM procrastinate_jobs WHERE id = ANY(:ids)"), {"ids": ids}
    )
    db.commit()


def test_0016_last_active_from_logins_and_tokens(
    logged_in: TestClient, db: Session, database_url: str
) -> None:
    """Updated: "last active" starts as the later of the last login and the
    last use of one's access tokens; using paperus keeps it current."""
    made = logged_in.post(
        "/api/me/tokens", json={"name": "Script", "scopes": ["papers.read"]}
    ).json()
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    db.close()
    command.downgrade(config, "0015")
    used = datetime(2026, 11, 1, tzinfo=UTC)
    db.execute(
        text("UPDATE users SET last_login_at = :at - interval '3 days'"),
        {"at": used},
    )
    db.execute(text("UPDATE access_tokens SET last_used_at = :at"), {"at": used})
    db.commit()
    db.close()
    command.upgrade(config, "head")

    [active] = db.scalars(select(User.last_active_at)).all()
    assert active == used
    db.close()
    # Using it with the token: now.
    logged_in.get("/api/items", headers={"Authorization": f"Bearer {made['token']}"})
    [active] = db.scalars(select(User.last_active_at)).all()
    assert active is not None and active > used


def test_0018_finds_the_covers_of_files_read_before(
    logged_in: TestClient, db: Session, database_url: str
) -> None:
    """Updated: a file read before with IOP's cover in front gets it noted,
    and the cover's passage leaves its text; a paper's own short page with
    a footer stays."""
    made = logged_in.post("/api/items", json={"metadata": {"title": "Floquet"}})
    file = logged_in.post(
        f"/api/items/{made.json()['id']}/files",
        files={"upload": ("p.pdf", b"%PDF-1.7\nx\n%%EOF\n", "application/pdf")},
    ).json()
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    db.close()
    command.downgrade(config, "0017")
    pages = {
        1: "To cite this article: T. Banerjee et al 2025 New J. Phys. 27 084506 "
        "View the article online for updates and enhancements.",
        2: "Exact Floquet flat band. Downloaded from https://iopscience.iop.org",
        3: "The paper itself, its last page.",
    }
    for page, words in pages.items():
        sha = hashlib.sha256(words.encode()).digest()
        db.execute(
            text("INSERT INTO chunks (sha256, text) VALUES (:sha, :text)"),
            {"sha": sha, "text": words},
        )
        db.execute(
            text(
                "INSERT INTO file_chunks (file_id, position, chunk_sha256, page,"
                " in_references) VALUES (:file, :page, :sha, :page, false)"
            ),
            {"file": file["id"], "page": page, "sha": sha},
        )
    db.commit()
    db.close()
    command.upgrade(config, "head")

    covers = db.execute(
        text("SELECT cover_pages FROM files WHERE id = :id"), {"id": file["id"]}
    ).scalar_one()
    left = db.execute(
        text("SELECT page FROM file_chunks WHERE file_id = :id ORDER BY page"),
        {"id": file["id"]},
    ).scalars()
    assert (covers, list(left)) == ([1], [2, 3])


def test_0023_marks_the_captions_of_files_read_before(
    logged_in: TestClient, db: Session, database_url: str
) -> None:
    """Updated: passages that are captions ("FIG. 2.", "Table I.") are
    marked; the text and a reference list's entry are not."""
    made = logged_in.post("/api/items", json={"metadata": {"title": "Floquet"}})
    file = logged_in.post(
        f"/api/items/{made.json()['id']}/files",
        files={"upload": ("p.pdf", b"%PDF-1.7\nx\n%%EOF\n", "application/pdf")},
    ).json()
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    db.close()
    command.downgrade(config, "0022")
    passages = [
        ("The text, about Fig. 2 and more.", False),
        ("FIG. 2. Quasienergies of the driven chain.", False),
        ("Table I: Parameters used.", False),
        ("Fig. 3 in [12] shows the same.", True),
    ]
    for position, (words, references) in enumerate(passages):
        sha = hashlib.sha256(words.encode()).digest()
        db.execute(
            text("INSERT INTO chunks (sha256, text) VALUES (:sha, :text)"),
            {"sha": sha, "text": words},
        )
        db.execute(
            text(
                "INSERT INTO file_chunks (file_id, position, chunk_sha256, page,"
                " in_references) VALUES (:file, :n, :sha, 1, :refs)"
            ),
            {"file": file["id"], "n": position, "sha": sha, "refs": references},
        )
    db.commit()
    db.close()
    command.upgrade(config, "head")
    marked = db.execute(
        text("SELECT caption FROM file_chunks WHERE file_id = :id ORDER BY position"),
        {"id": file["id"]},
    ).scalars()
    assert list(marked) == [False, True, True, False]


def test_0024_labels_the_captions_of_files_read_before(
    logged_in: TestClient, db: Session, database_url: str
) -> None:
    """Updated: a caption passage gets what it labels, as figure_label
    writes it (spaces collapsed); a caption's continuation and the text none."""
    made = logged_in.post("/api/items", json={"metadata": {"title": "Floquet"}})
    file = logged_in.post(
        f"/api/items/{made.json()['id']}/files",
        files={"upload": ("p.pdf", b"%PDF-1.7\nx\n%%EOF\n", "application/pdf")},
    ).json()
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    db.close()
    command.downgrade(config, "0023")
    passages = [
        ("The text, about Fig. 2 and more.", False),
        ("FIG. 2. Quasienergies of the driven chain.", True),
        ("Table  I: Parameters used.", True),
        ("Abbildung 4b | Der Aufbau.", True),
        ("and the rest of a long caption.", True),
    ]
    for position, (words, caption) in enumerate(passages):
        sha = hashlib.sha256(words.encode()).digest()
        db.execute(
            text("INSERT INTO chunks (sha256, text) VALUES (:sha, :text)"),
            {"sha": sha, "text": words},
        )
        db.execute(
            text(
                "INSERT INTO file_chunks (file_id, position, chunk_sha256, page,"
                " caption) VALUES (:file, :n, :sha, 1, :caption)"
            ),
            {"file": file["id"], "n": position, "sha": sha, "caption": caption},
        )
    db.commit()
    db.close()
    command.upgrade(config, "head")
    labels = db.execute(
        text("SELECT figure FROM file_chunks WHERE file_id = :id ORDER BY position"),
        {"id": file["id"]},
    ).scalars()
    assert list(labels) == [None, "FIG. 2", "Table I", "Abbildung 4b", None]
    assert [page_layout.figure_label(w) for w, _ in passages[1:4]] == [
        "FIG. 2",
        "Table I",
        "Abbildung 4b",
    ]


def test_0025_gives_papers_their_average_vectors(
    logged_in: TestClient, db: Session, database_url: str
) -> None:
    """Each paper's passages' average per model, without its reference list
    and its files in the trash, at its change number."""
    made = logged_in.post("/api/items", json={"metadata": {"title": "Floquet"}})
    item = made.json()["id"]
    upload = ("p.pdf", b"%PDF-1.7\nx\n%%EOF\n", "application/pdf")
    kept = logged_in.post(f"/api/items/{item}/files", files={"upload": upload}).json()
    upload = ("q.pdf", b"%PDF-1.7\ny\n%%EOF\n", "application/pdf")
    trashed = logged_in.post(f"/api/items/{item}/files", files={"upload": upload})
    logged_in.delete(f"/api/files/{trashed.json()['id']}")
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    db.close()
    command.downgrade(config, "0024")
    passages = [
        (kept["id"], "Driven chains.", False, {"a": "[1,0]", "b": "[0,1]"}),
        (kept["id"], "Quasienergies.", False, {"a": "[0,1]"}),
        (kept["id"], "[1] A reference.", True, {"a": "[1,1]"}),
        (trashed.json()["id"], "Trashed text.", False, {"a": "[9,9]"}),
    ]
    for position, (file_id, words, references, vectors) in enumerate(passages):
        sha = hashlib.sha256(words.encode()).digest()
        db.execute(
            text("INSERT INTO chunks (sha256, text) VALUES (:sha, :text)"),
            {"sha": sha, "text": words},
        )
        db.execute(
            text(
                "INSERT INTO file_chunks (file_id, position, chunk_sha256, page,"
                " in_references) VALUES (:file, :n, :sha, 1, :refs)"
            ),
            {"file": file_id, "n": position, "sha": sha, "refs": references},
        )
        for model, vector in vectors.items():
            db.execute(
                text(
                    "INSERT INTO embeddings (chunk_sha256, model, embedding)"
                    " VALUES (:sha, :model, CAST(:vector AS halfvec))"
                ),
                {"sha": sha, "model": model, "vector": vector},
            )
    db.commit()
    db.close()
    command.upgrade(config, "head")
    rows = db.execute(
        text(
            "SELECT pv.model, pv.passages, pv.embedding::text,"
            " pv.change = i.change AS current"
            " FROM paper_vectors pv JOIN items i ON i.id = pv.item_id"
            " WHERE pv.item_id = :id ORDER BY pv.model"
        ),
        {"id": item},
    ).all()
    assert [tuple(r) for r in rows] == [
        ("a", 2, "[0.5,0.5]", True),
        ("b", 1, "[0,1]", True),
    ]


def test_0026_marks_the_files_embedded_with_each_model(
    logged_in: TestClient, db: Session, database_url: str
) -> None:
    """A file read, whose passages outside its reference list all have a
    model's vectors, is marked embedded with that model."""
    made = logged_in.post("/api/items", json={"metadata": {"title": "Floquet"}})
    item = made.json()["id"]
    upload = ("p.pdf", b"%PDF-1.7\nx\n%%EOF\n", "application/pdf")
    file = logged_in.post(f"/api/items/{item}/files", files={"upload": upload}).json()
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    db.close()
    command.downgrade(config, "0025")
    passages = [
        ("Driven chains.", False, ("a", "b")),
        ("Quasienergies.", False, ("a",)),
        ("[1] A reference.", True, ()),
    ]
    for position, (words, references, models) in enumerate(passages):
        sha = hashlib.sha256(words.encode()).digest()
        db.execute(
            text("INSERT INTO chunks (sha256, text) VALUES (:sha, :text)"),
            {"sha": sha, "text": words},
        )
        db.execute(
            text(
                "INSERT INTO file_chunks (file_id, position, chunk_sha256, page,"
                " in_references) VALUES (:file, :n, :sha, 1, :refs)"
            ),
            {"file": file["id"], "n": position, "sha": sha, "refs": references},
        )
        for model in models:
            db.execute(
                text(
                    "INSERT INTO embeddings (chunk_sha256, model, embedding)"
                    " VALUES (:sha, :model, CAST('[1,0]' AS halfvec))"
                ),
                {"sha": sha, "model": model},
            )
    db.execute(
        text("UPDATE files SET text_status = 'done' WHERE id = :id"), {"id": file["id"]}
    )
    db.commit()
    db.close()
    command.upgrade(config, "head")
    marked = db.execute(
        text("SELECT model FROM embedded_files WHERE file_id = :id ORDER BY model"),
        {"id": file["id"]},
    ).scalars()
    assert list(marked) == ["a"]


def test_0027_marks_the_pdfs_whose_figures_are_embedded(
    db: Session, database_url: str
) -> None:
    """A PDF whose current layouts' captioned figures all have a model's
    vectors is marked embedded with that model; outdated layouts are not."""
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    db.close()
    command.downgrade(config, "0026")
    figure = {"x": 0, "y": 0, "width": 1, "height": 1}
    pages = [
        {"figures": [{**figure, "caption": "FIG. 1"}, figure]},
        {"figures": [{**figure, "caption": "FIG. 2"}]},
    ]
    current, old = b"\x01" * 32, b"\x02" * 32
    for sha, version in ((current, 10), (old, 9)):
        db.execute(
            text("INSERT INTO blobs (sha256, size) VALUES (:sha, 1)"), {"sha": sha}
        )
        db.execute(
            text(
                "INSERT INTO page_layouts (blob_sha256, version, pages)"
                " VALUES (:sha, :version, CAST(:pages AS jsonb))"
            ),
            {"sha": sha, "version": version, "pages": json.dumps(pages)},
        )
    for sha, page, label, model in (
        (current, 1, "FIG. 1", "a"),
        (current, 2, "FIG. 2", "a"),
        (current, 1, "FIG. 1", "b"),
        (old, 1, "FIG. 1", "a"),
        (old, 2, "FIG. 2", "a"),
    ):
        db.execute(
            text(
                "INSERT INTO figures (blob_sha256, page, label, width, height, png)"
                " VALUES (:sha, :page, :label, 1, 1, '') ON CONFLICT DO NOTHING"
            ),
            {"sha": sha, "page": page, "label": label},
        )
        db.execute(
            text(
                "INSERT INTO figure_embeddings (blob_sha256, page, label, model,"
                " embedding) VALUES (:sha, :page, :label, :model,"
                " CAST('[1,0]' AS halfvec))"
            ),
            {"sha": sha, "page": page, "label": label, "model": model},
        )
    db.commit()
    db.close()
    command.upgrade(config, "head")
    marked = db.execute(
        text("SELECT blob_sha256, model FROM embedded_figures ORDER BY model")
    ).all()
    assert [tuple(m) for m in marked] == [(current, "a")]


def test_0028_gives_waiting_jobs_a_lock_mode(db: Session, database_url: str) -> None:
    """Jobs waiting under procrastinate 3.10's schema keep their lock and get
    3.12's lock mode; down again, they are still there."""
    config = Config(SERVER_DIR / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    db.close()
    command.downgrade(config, "0027")
    [job] = db.execute(
        text(
            "SELECT procrastinate_defer_jobs_v1(ARRAY[ROW('text',"
            " 'paperus:extract_text', 0, 'a file', NULL, '{}', NULL)"
            "::procrastinate_job_to_defer_v1])"
        )
    ).scalar_one()
    db.commit()
    db.close()
    command.upgrade(config, "head")
    row = db.execute(
        text("SELECT lock, lock_mode FROM procrastinate_jobs WHERE id = :id"),
        {"id": job},
    ).one()
    assert tuple(row) == ("a file", "ordered")
    db.close()
    command.downgrade(config, "0027")
    assert (
        db.execute(
            text("SELECT lock FROM procrastinate_jobs WHERE id = :id"), {"id": job}
        ).scalar_one()
        == "a file"
    )
    db.close()
    command.upgrade(config, "head")
    db.execute(text("DELETE FROM procrastinate_jobs WHERE id = :id"), {"id": job})
    db.commit()


PROCRASTINATE_OBJECTS = """
SELECT 'function ' || p.oid::regprocedure::text || ' '
       || md5(regexp_replace(p.prosrc, '[[:space:]]+', ' ', 'g')) FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = :schema AND p.proname LIKE 'procrastinate%'
UNION ALL
SELECT 'type ' || t.typname FROM pg_type t
  JOIN pg_namespace n ON n.oid = t.typnamespace
 WHERE n.nspname = :schema AND t.typname LIKE 'procrastinate%'
   AND t.typtype IN ('e', 'c')
UNION ALL
SELECT 'column ' || c.table_name || '.' || c.column_name || ' ' || c.data_type
  FROM information_schema.columns c
 WHERE c.table_schema = :schema AND c.table_name LIKE 'procrastinate%'
UNION ALL
SELECT 'index ' || replace(indexdef, :schema || '.', '') FROM pg_indexes
 WHERE schemaname = :schema AND tablename LIKE 'procrastinate%'
"""


def test_the_job_queue_has_the_schema_of_the_installed_procrastinate(
    db: Session,
) -> None:
    """After an update of procrastinate that changes its schema, this fails
    until a migration brings its migration files (as 0028 does)."""
    schema = (Path(procrastinate.__file__).parent / "sql" / "schema.sql").read_text()
    db.execute(text("DROP SCHEMA IF EXISTS fresh_procrastinate CASCADE"))
    db.execute(text("CREATE SCHEMA fresh_procrastinate"))
    db.execute(text("SET LOCAL search_path TO fresh_procrastinate, public"))
    # Straight to psycopg: without parameters it leaves the % in LIKE alone.
    psycopg = db.connection().connection.driver_connection
    assert psycopg is not None
    psycopg.execute(schema)
    try:
        objects = {
            name: set(
                db.execute(text(PROCRASTINATE_OBJECTS), {"schema": name}).scalars()
            )
            for name in ("public", "fresh_procrastinate")
        }
    finally:
        db.rollback()
    # Names print with their schema when it is not the first in the path.
    public, fresh = (
        {o.replace(f"{name}.", "") for o in objects[name]}
        for name in ("public", "fresh_procrastinate")
    )
    assert public == fresh
