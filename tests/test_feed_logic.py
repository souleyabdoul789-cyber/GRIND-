from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import routes_posts
import routes_moderation
from database import Base
from models import Post, PostLike, PostCommentaire
from routes_avatar import _revision_avatar_suivante, _serialiser as serialiser_avatar, obtenir_plusieurs_avatars
from schemas import LikeToggle, SessionRequest


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


def creer_post(db, auteur="alice"):
    post = Post(auteur_username=auteur, categorie="demonstration", contenu="Exercice")
    db.add(post)
    db.commit()
    db.refresh(post)
    return post


def test_like_toggle_schema_keeps_legacy_compatibility():
    assert LikeToggle(session_token="session").aime is None
    assert LikeToggle(session_token="session", aime=True).aime is True
    assert LikeToggle(session_token="session", aime=False).aime is False


def test_feed_statistics_are_batched_and_reader_specific(db):
    post_a = creer_post(db, "alice")
    post_b = creer_post(db, "carol")
    db.add_all([
        PostLike(post_id=post_a.id, username="bob"),
        PostLike(post_id=post_a.id, username="carol"),
        PostLike(post_id=post_b.id, username="alice"),
        PostCommentaire(post_id=post_a.id, username="bob", contenu="Bien vu"),
        PostCommentaire(post_id=post_a.id, username="carol", contenu="Merci"),
    ])
    db.commit()

    stats_bob = routes_posts._statistiques_posts([post_a, post_b], db, "bob")
    assert stats_bob["likes"] == {post_a.id: 2, post_b.id: 1}
    assert stats_bob["commentaires"] == {post_a.id: 2}
    assert stats_bob["aimes"] == {post_a.id}

    stats_alice = routes_posts._statistiques_posts([post_a, post_b], db, "alice")
    assert stats_alice["aimes"] == {post_b.id}


@pytest.mark.asyncio
async def test_like_endpoint_is_idempotent_for_explicit_state(db, monkeypatch):
    post = creer_post(db, "alice")
    monkeypatch.setattr(routes_posts, "verifier_session", lambda *_args, **_kwargs: "bob")

    async def no_push(*_args, **_kwargs):
        return None

    monkeypatch.setattr(routes_posts, "envoyer_notifications_push", no_push)

    liked = await routes_posts.toggler_like(
        post.id, LikeToggle(session_token="session", aime=True), db
    )
    liked_again = await routes_posts.toggler_like(
        post.id, LikeToggle(session_token="session", aime=True), db
    )
    assert liked["like"] is True
    assert liked_again["like"] is True
    assert db.query(PostLike).filter_by(post_id=post.id, username="bob").count() == 1

    unliked = await routes_posts.toggler_like(
        post.id, LikeToggle(session_token="session", aime=False), db
    )
    unliked_again = await routes_posts.toggler_like(
        post.id, LikeToggle(session_token="session", aime=False), db
    )
    assert unliked["like"] is False
    assert unliked_again["like"] is False
    assert db.query(PostLike).filter_by(post_id=post.id, username="bob").count() == 0


@pytest.mark.asyncio
async def test_feed_cursor_pagination_keeps_older_posts_reachable(db):
    creer_post(db, "first")
    creer_post(db, "second")
    creer_post(db, "third")

    first_page = await routes_posts.lister_posts(None, None, limit=2, db=db)
    assert len(first_page["posts"]) == 2
    assert first_page["has_more"] is True
    assert first_page["next_before_id"] is not None

    second_page = await routes_posts.lister_posts(
        None, None, limit=2, before_id=first_page["next_before_id"], db=db
    )
    assert len(second_page["posts"]) == 1
    assert second_page["has_more"] is False
    assert first_page["posts"][0]["id"] > second_page["posts"][0]["id"]


def test_avatar_serializer_exposes_revision_and_accessories():
    from models import AvatarConfig

    revision = datetime(2026, 12, 3, 12, 0, 0, 123456, tzinfo=timezone.utc)
    avatar = AvatarConfig(
        username="student",
        genre="genre_neutre",
        accessoires_json='{"collier":"collier_medaille","sac":"sac_dos"}',
        updated_at=revision,
    )
    result = serialiser_avatar(avatar)
    assert result["accessoires"] == {"collier": "collier_medaille", "sac": "sac_dos"}
    assert result["updated_at"] == revision.isoformat()

def test_avatar_revision_is_monotonic_at_second_precision():
    previous = datetime(2099, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert _revision_avatar_suivante(previous) == datetime(2099, 1, 1, 0, 0, 1, tzinfo=timezone.utc)

@pytest.mark.asyncio
async def test_avatar_batch_lookup_returns_current_configs_and_missing_users(db):
    from models import AvatarConfig

    db.add(AvatarConfig(
        username="student_one",
        genre="genre_garcon",
        accessoires_json='{"sac":"sac_dos"}',
    ))
    db.commit()

    result = await obtenir_plusieurs_avatars(["student_one", "student_two"], db)
    assert result["avatars"]["student_one"]["accessoires"] == {"sac": "sac_dos"}
    assert result["avatars"]["student_two"] is None


@pytest.mark.asyncio
async def test_admin_preview_passes_database_session_to_actor(db, monkeypatch):
    monkeypatch.setattr(routes_moderation, "verifier_session", lambda *_args, **_kwargs: "admin")
    monkeypatch.setattr(routes_moderation, "role_de", lambda *_args, **_kwargs: routes_moderation.ROLE_ADMIN)

    result = await routes_moderation.apercu(SessionRequest(session_token="session"), db)

    assert result["nb_comptes"] == 0
    assert result["nb_equipe"] == 0
