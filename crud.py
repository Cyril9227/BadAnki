# crud.py
# This file contains functions for Create, Read, Update, Delete (CRUD) operations.
# It helps separate the database interaction logic from the API routing logic.

import logging
import os
import posixpath
import random
import time
import frontmatter
import psycopg2
from datetime import date, datetime, timedelta
from psycopg2 import extras
from key_encryption import decrypt_secret, encrypt_secret
from parsing import sanitize_tags

logger = logging.getLogger(__name__)

# --- Spaced Repetition Constants ---
EASE_FACTOR_MODIFIER = 0.1
MIN_EASE_FACTOR = 1.3
EASE_FACTOR_PENALTY = 0.2
INITIAL_INTERVAL = 1
# Cap interval growth (~100 years): repeated "remembered" ratings otherwise
# compound until due_date overflows datetime.max and the card 500s forever.
MAX_INTERVAL_DAYS = 36500
# Anki's convention: a card is "mature" once its interval reaches three weeks.
MATURE_INTERVAL_DAYS = 21

# How much of a course document to fetch when only the frontmatter matters
# (titles, tags). Frontmatter blocks are tiny; documents can reach 1 MB.
FRONTMATTER_HEAD_LEN = 2048

# --- User CRUD Functions ---

_PROFILE_KEY_COLUMNS = ("gemini_api_key", "anthropic_api_key", "openai_api_key")


def _decrypt_profile_row(row):
    """API keys are encrypted at rest; ciphertext must never leave the data
    layer, so every profile fetcher decrypts before returning."""
    if row is None:
        return None
    row = dict(row)
    for column in _PROFILE_KEY_COLUMNS:
        if column in row:
            row[column] = decrypt_secret(row[column])
    return row


def get_profile_by_auth_id(conn, auth_user_id: str):
    """Fetches a profile using the Supabase auth user ID."""
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute("SELECT * FROM profiles WHERE auth_user_id = %s", (auth_user_id,))
        return _decrypt_profile_row(cursor.fetchone())

def create_profile(conn, username: str, auth_user_id: str) -> bool:
    """
    Creates a new profile linked to a Supabase auth user, seeding the env
    GEMINI_API_KEY when set. Idempotent; returns True if a new profile was
    created. One email can map to two auth users (Supabase doesn't
    identity-link unverified accounts), so a taken username is retried with
    a unique suffix — display paths only ever show the part before '@'.
    """
    for name in (username, f"{username}#{str(auth_user_id)[:8]}"):
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO profiles (username, auth_user_id, gemini_api_key)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (auth_user_id) DO NOTHING
                    """,
                    (name, auth_user_id, encrypt_secret(os.environ.get("GEMINI_API_KEY")))
                )
                # rowcount is 1 if a row was inserted, 0 if ON CONFLICT happened.
                is_new_user = cursor.rowcount > 0
            conn.commit()
            return is_new_user
        except psycopg2.IntegrityError:
            conn.rollback()
        except Exception:
            conn.rollback()
            logger.exception("Failed to create profile for auth_user_id=%s", auth_user_id)
            return False
    logger.error("No unique username available for auth_user_id=%s", auth_user_id)
    return False

def get_user_by_telegram_chat_id(conn, chat_id: int):
    """Fetches a user by their Telegram chat ID."""
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute("SELECT * FROM profiles WHERE telegram_chat_id = %s", (str(chat_id),))
        return _decrypt_profile_row(cursor.fetchone())

def link_telegram_chat(conn, auth_user_id: str, chat_id: int):
    """Points a Telegram chat at exactly one profile: the verified owner's.

    Only called from the bot's /start deep-link handler — the one place a
    caller has actually proven they control the chat — so taking the chat_id
    over from any other profile is correct, and keeps chat_ids unique
    without a schema constraint.
    """
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE profiles SET telegram_chat_id = NULL WHERE telegram_chat_id = %s AND auth_user_id != %s",
                (str(chat_id), auth_user_id),
            )
            cursor.execute(
                "UPDATE profiles SET telegram_chat_id = %s WHERE auth_user_id = %s",
                (str(chat_id), auth_user_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def delete_standalone_rows_for_user(conn, auth_user_id: str) -> None:
    """Removes the user's rows from the standalone tables that no FK cascades
    (review_activity, folders). Called right after the auth user is deleted,
    so the leaderboard cannot keep a ghost "anonymous" reviewer for 30 days
    and no folder names outlive the account. Best-effort per table, like
    every other access to these tables: a missing table is not an error."""
    for table in ("review_activity", "folders"):
        try:
            with conn.cursor() as cursor:
                cursor.execute(f"DELETE FROM {table} WHERE user_id = %s", (auth_user_id,))
            conn.commit()
        except Exception as e:
            logger.info("Could not clear %s for a deleted account: %s", table, e)
            _rollback_quietly(conn)


# --- Course & Folder CRUD Functions ---

# Explicitly created folders live in the standalone folders table (see
# database.sql); folders that contain files are implicit in course paths.
# Access is best-effort so the app keeps working until the folders migration
# has been applied — legacy `.placeholder` rows keep rendering as folders in
# the meantime.

def _escape_like(path: str) -> str:
    return path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _exec_folders(conn, sql: str, params: tuple) -> int:
    """Best-effort statement against the folders table. Returns the affected
    row count, or 0 when the table isn't available yet. Destination conflicts
    (IntegrityError) do surface to the caller."""
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            affected = cursor.rowcount
        conn.commit()
        return affected
    except psycopg2.IntegrityError:
        _rollback_quietly(conn)
        raise
    except Exception as e:
        logger.info("Folders table unavailable: %s", e)
        _rollback_quietly(conn)
        return 0


def _get_folder_paths(conn, auth_user_id: str) -> list:
    try:
        with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
            cursor.execute("SELECT path FROM folders WHERE user_id = %s", (auth_user_id,))
            return [row["path"] for row in cursor.fetchall()]
    except Exception as e:
        logger.info("Folders table unavailable: %s", e)
        _rollback_quietly(conn)
        return []


def _head_metadata(head: str) -> dict:
    """Frontmatter metadata parsed from a document head — {} when the YAML is
    invalid or parses to a non-dict, so callers can .get() unconditionally."""
    try:
        metadata = frontmatter.loads(head).metadata
        return metadata if isinstance(metadata, dict) else {}
    except Exception:
        return {}


def course_display_title(metadata: dict, fallback: str) -> str:
    """The frontmatter title, or the fallback when it is missing or blank. A
    bare "title:" line parses to None, which .get(key, default) lets through
    and the pages then printed as "None"."""
    title = metadata.get('title')
    return (str(title).strip() if title is not None else "") or fallback


def _course_title(head: str, fallback: str) -> str:
    return course_display_title(_head_metadata(head), fallback)


def _build_course_tree(entries) -> list:
    """Builds the nested course tree from {path, head} rows. A row whose
    basename is `.placeholder` marks a directory (explicitly created, possibly
    empty); other rows are files, titled from their frontmatter head."""
    nodes = {}
    for entry in entries:
        path = entry['path']
        is_placeholder = posixpath.basename(path) == '.placeholder'
        if is_placeholder:
            path = posixpath.dirname(path)
            if not path:
                continue

        path_parts = [part for part in path.split('/') if part]
        for i in range(len(path_parts)):
            current_path = "/".join(path_parts[:i + 1])
            if current_path in nodes:
                continue
            is_dir = (i < len(path_parts) - 1) or is_placeholder
            node = {
                "name": path_parts[i],
                "path": current_path,
                "type": "directory" if is_dir else "file",
                "depth": i,
                "children": [],
            }
            if not is_dir:
                node['title'] = _course_title(entry['head'], path_parts[i])
            nodes[current_path] = node

            parent_path = posixpath.dirname(current_path)
            if parent_path in nodes:
                nodes[parent_path]['children'].append(node)

    def sort_children(node):
        node['children'].sort(key=lambda x: x['name'])
        for child in node['children']:
            sort_children(child)

    root_nodes = [node for path, node in nodes.items() if posixpath.dirname(path) == '']
    for root_node in root_nodes:
        sort_children(root_node)
    return sorted(root_nodes, key=lambda x: x['name'])


def get_courses_tree_for_user(conn, auth_user_id: str):
    """Hierarchical course tree for a user. Fetches only each document's head
    (enough for the frontmatter title) instead of streaming whole courses."""
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute(
            "SELECT path, LEFT(content, %s) AS head FROM courses WHERE user_id = %s ORDER BY path",
            (FRONTMATTER_HEAD_LEN, auth_user_id),
        )
        entries = list(cursor.fetchall())
    # Explicit folders render through the same pathway legacy placeholder rows
    # used (and still use, until the folders migration runs).
    entries += [{"path": f"{p}/.placeholder", "head": ""} for p in _get_folder_paths(conn, auth_user_id)]
    return _build_course_tree(entries)

def get_courses_overview_for_user(conn, auth_user_id: str):
    """Flat course list ({path, display, updated_at}) plus sorted tags, from a
    single head scan — the server-rendered /courses page needs both, and
    fetching them separately would scan the same rows twice. updated_at is
    None for files created but never saved (create_course_item_for_user
    doesn't set it)."""
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute(
            "SELECT path, updated_at, LEFT(content, %s) AS head FROM courses WHERE user_id = %s ORDER BY path",
            (FRONTMATTER_HEAD_LEN, auth_user_id),
        )
        rows = cursor.fetchall()

    courses, tags = [], set()
    for row in rows:
        name = posixpath.basename(row["path"])
        if name.lower().endswith(".md"):
            name = name[:-3]
        # One frontmatter parse per row covers both the title and the tags.
        metadata = _head_metadata(row["head"])
        courses.append({
            "path": row["path"],
            "display": course_display_title(metadata, name),
            "updated_at": row["updated_at"],
        })
        tags.update(sanitize_tags(metadata.get("tags")))
    return courses, sorted(tags)


def get_course_content_for_user(conn, course_path: str, auth_user_id: str):
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute("SELECT content FROM courses WHERE path = %s AND user_id = %s", (course_path, auth_user_id))
        return cursor.fetchone()

def save_course_content_for_user(conn, path: str, content: str, auth_user_id: str):
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO courses (path, content, user_id, updated_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (path, user_id) DO UPDATE SET
                    content = EXCLUDED.content,
                    updated_at = EXCLUDED.updated_at
                """,
                (path, content, auth_user_id, datetime.now())
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

def create_course_item_for_user(conn, path: str, item_type: str, auth_user_id: str):
    if item_type in ('directory', 'folder'):
        _exec_folders(
            conn,
            "INSERT INTO folders (user_id, path) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (auth_user_id, path.rstrip('/')),
        )
        return
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO courses (path, content, user_id) VALUES (%s, %s, %s) ON CONFLICT (path, user_id) DO NOTHING",
                (path, "---\ntitle: New Course\ntags: \n---\n\n", auth_user_id)
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

def delete_course_item_for_user(conn, path: str, item_type: str, auth_user_id: str):
    try:
        with conn.cursor() as cursor:
            if item_type == 'file':
                cursor.execute("DELETE FROM courses WHERE path = %s AND user_id = %s", (path, auth_user_id))
            elif item_type in ['directory', 'folder']:
                # Children, plus any legacy placeholder row for the folder itself.
                cursor.execute(
                    "DELETE FROM courses WHERE (path = %s OR path LIKE %s ESCAPE '\\') AND user_id = %s",
                    (f"{path.rstrip('/')}/.placeholder", f"{_escape_like(path)}/%", auth_user_id)
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    if item_type in ('directory', 'folder'):
        # The folder itself and any explicit subfolders.
        _exec_folders(
            conn,
            "DELETE FROM folders WHERE (path = %s OR path LIKE %s ESCAPE '\\') AND user_id = %s",
            (path, f"{_escape_like(path)}/%", auth_user_id),
        )

def rename_course_item_for_user(conn, old_path: str, new_path: str, item_type: str, auth_user_id: str) -> bool:
    """Renames/moves a file, or a folder with everything under it. Returns
    True when something was renamed; raises psycopg2.IntegrityError when the
    destination already exists (UNIQUE (user_id, path))."""
    try:
        with conn.cursor() as cursor:
            if item_type == 'file':
                cursor.execute(
                    "UPDATE courses SET path = %s WHERE path = %s AND user_id = %s",
                    (new_path, old_path, auth_user_id)
                )
            else:
                # substr() is 1-indexed: everything after the old prefix keeps
                # its relative path under the new one.
                cursor.execute(
                    "UPDATE courses SET path = %s || substr(path, %s) WHERE path LIKE %s ESCAPE '\\' AND user_id = %s",
                    (new_path, len(old_path) + 1, f"{_escape_like(old_path)}/%", auth_user_id)
                )
            renamed = cursor.rowcount > 0
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    if item_type != 'file':
        # The folder row itself (substr past the end yields '') and subfolders.
        moved = _exec_folders(
            conn,
            "UPDATE folders SET path = %s || substr(path, %s) WHERE (path = %s OR path LIKE %s ESCAPE '\\') AND user_id = %s",
            (new_path, len(old_path) + 1, old_path, f"{_escape_like(old_path)}/%", auth_user_id),
        )
        renamed = renamed or moved > 0
    return renamed

def get_all_tags_for_user(conn, auth_user_id: str):
    """Fetches all unique tags for a user from their courses."""
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute(
            "SELECT LEFT(content, %s) AS content FROM courses WHERE user_id = %s",
            (FRONTMATTER_HEAD_LEN, auth_user_id))
        courses = cursor.fetchall()

    all_tags = set()
    for course in courses:
        try:
            post = frontmatter.loads(course['content'])
            all_tags.update(sanitize_tags(post.metadata.get('tags')))
        except Exception:
            # Ignore content that can't be parsed
            continue

    return sorted(all_tags)

def get_courses_by_tag_for_user(conn, tag: str, auth_user_id: str):
    """Fetches all courses for a user that have a specific tag."""
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute(
            "SELECT path, LEFT(content, %s) AS content FROM courses WHERE user_id = %s",
            (FRONTMATTER_HEAD_LEN, auth_user_id))
        courses = cursor.fetchall()

    tagged_courses = []
    for course in courses:
        try:
            post = frontmatter.loads(course['content'])
            if tag.lower() in sanitize_tags(post.metadata.get('tags')):
                tagged_courses.append({
                    'path': course['path'],
                    'title': course_display_title(post.metadata, posixpath.basename(course['path']).replace('.md', ''))
                })
        except Exception:
            continue

    return tagged_courses

# --- Card CRUD Functions ---

def get_review_cards_for_user(conn, auth_user_id: str, exclude_ids=None, tag=None):
    """Earliest due card, minus any the client set aside this session, and
    optionally scoped to one theme."""
    query = "SELECT * FROM cards WHERE user_id = %s AND due_date <= %s"
    params = [auth_user_id, datetime.now()]
    if exclude_ids:
        query += " AND NOT (id = ANY(%s))"
        params.append(list(exclude_ids))
    if tag and has_card_tags(conn):
        query += " AND %s = ANY(tags)"
        params.append(tag)
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute(query + " ORDER BY due_date LIMIT 1", params)
        return cursor.fetchone()

def get_review_stats_for_user(conn, auth_user_id: str):
    """Every deck counter the UI shows, in one pass over the user's cards.

    Runs on every review-loop request, so it has to stay a single scan — but
    extra FILTER aggregates ride that scan for free (same rows, same index,
    a few more comparisons), which is why /stats reads its composition from
    here instead of a second near-identical query.

    new/young/mature partition the deck. `interval = 0` is exactly "never
    rated": every rating moves the interval to at least INITIAL_INTERVAL.
    The predicate used to carry an `and ease_factor = 2.5` conjunct that the
    scheduler makes redundant; dropping it is what lets the three buckets sum
    to total_cards.
    """
    query = """
    SELECT
        COUNT(*) AS total_cards,
        COUNT(*) FILTER (WHERE due_date <= %s) AS due_today,
        COUNT(*) FILTER (WHERE due_date < %s) AS due_week,
        COUNT(*) FILTER (WHERE interval = 0) AS new_cards,
        COUNT(*) FILTER (WHERE interval > 0 AND interval < %s) AS young,
        COUNT(*) FILTER (WHERE interval >= %s) AS mature
    FROM cards WHERE user_id = %s;
    """
    # Plain timestamp bounds (not due_date::date) keep the (user_id, due_date)
    # index usable, as in get_review_heatmap_for_user. due_week runs to the end
    # of the seventh day ahead and counts anything already overdue, so the tile
    # reads as "work waiting in the next week".
    week_end = datetime.combine(date.today() + timedelta(days=8), datetime.min.time())
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute(query, (datetime.now(), week_end, MATURE_INTERVAL_DAYS,
                               MATURE_INTERVAL_DAYS, auth_user_id))
        return cursor.fetchone()


# The review loop reads only `current` off the streak, and a current streak is
# by definition an unbroken run ending today or yesterday — so a bounded window
# is all this call site can use, and array_agg stays bounded as history grows.
REVIEW_STREAK_WINDOW_DAYS = 400

# {tag_clause} is empty unless a theme is active, so the SQL never names the
# tags column on a database where the migration hasn't run. When a theme IS
# active it scopes the counters too: "Due Today 7 / Total 45" then reads as
# 45 cards in this theme, which is what the badge above it says you are in.
_REVIEW_STATE_QUERY_TEMPLATE = """
WITH counters AS (
    SELECT
        COUNT(*) AS total_cards,
        COUNT(*) FILTER (WHERE due_date <= %(now)s) AS due_today,
        COUNT(*) FILTER (WHERE due_date < %(week_end)s) AS due_week,
        COUNT(*) FILTER (WHERE interval = 0) AS new_cards,
        COUNT(*) FILTER (WHERE interval > 0 AND interval < %(mature)s) AS young,
        COUNT(*) FILTER (WHERE interval >= %(mature)s) AS mature
    FROM cards WHERE user_id = %(uid)s {tag_clause}
), next_card AS (
    SELECT id, question, answer, card_type
    FROM cards
    WHERE user_id = %(uid)s
      AND due_date <= %(now)s
      AND NOT (id = ANY(%(exclude)s::int[]))
      {tag_clause}
    ORDER BY due_date
    LIMIT 1
), activity AS (
    SELECT array_agg(day ORDER BY day DESC) AS days
    FROM review_activity
    WHERE user_id = %(uid)s AND day >= CURRENT_DATE - %(streak_window)s
)
SELECT counters.*, activity.days,
       next_card.id AS card_id, next_card.question, next_card.answer, next_card.card_type
FROM counters CROSS JOIN activity LEFT JOIN next_card ON true
"""
_TAG_CLAUSE = "AND %(tag)s = ANY(tags)"


def get_due_tag_counts_for_user(conn, auth_user_id: str):
    """[(tag, due_count)] over cards due right now, busiest theme first.

    Drives the Focus chips: a theme is only offered when it actually has work
    waiting, so the row disappears on a day with nothing tagged due rather
    than presenting empty choices.
    """
    if not has_card_tags(conn):
        return []
    try:
        with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
            cursor.execute(
                """
                SELECT tag, COUNT(*) AS due
                FROM cards, unnest(tags) AS tag
                WHERE user_id = %s AND due_date <= %s
                GROUP BY tag
                ORDER BY due DESC, tag
                """,
                (auth_user_id, datetime.now()),
            )
            return [(r["tag"], r["due"]) for r in cursor.fetchall()]
    except Exception as e:
        logger.info("Card tags unavailable: %s", e)
        _rollback_quietly(conn)
        return []


def get_card_theme_options_for_user(conn, auth_user_id: str) -> list:
    """Every theme the picker can offer: the user's existing card themes plus
    their course tags, since a generated batch inherits the latter and a
    hand-made card usually belongs with one of them. Sorted; [] without the
    column, like the rest of the feature."""
    if not has_card_tags(conn):
        return []
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT tag FROM cards, unnest(tags) AS tag WHERE user_id = %s",
                (auth_user_id,),
            )
            themes = {row[0] for row in cursor.fetchall()}
    except Exception as e:
        logger.info("Card tags unavailable: %s", e)
        _rollback_quietly(conn)
        return []
    themes.update(get_all_tags_for_user(conn, auth_user_id))
    return sorted(themes)


def get_review_state_for_user(conn, auth_user_id: str, exclude_ids=None, tag=None):
    """Everything one turn of the review loop needs, in a single round trip.

    Returns (card_row_or_None, counters_row, current_streak_or_None). Rating,
    skipping and undoing all re-run this, and it used to be three sequential
    queries — three pooler round trips on the app's hottest path.

    counters and next_card both scan `cards`, so they were always safe to
    merge. review_activity is best-effort everywhere else in this module, and
    folding it in means a missing table would take the card and the counters
    down with it — hence the fallback, which defers to the three original
    helpers and their own guards rather than repeating any SQL. The same
    fallback covers a database old enough to lack the card_type column, which
    this query names explicitly.
    """
    params = {
        "uid": auth_user_id,
        "now": datetime.now(),
        "week_end": datetime.combine(date.today() + timedelta(days=8), datetime.min.time()),
        "mature": MATURE_INTERVAL_DAYS,
        # An empty array makes `id = ANY(...)` false for every row, so the
        # clause needs no conditional assembly.
        "exclude": list(exclude_ids or []),
        "streak_window": REVIEW_STREAK_WINDOW_DAYS,
        "tag": tag,
    }
    # A theme only reaches the SQL when the column is there to support it.
    active_tag = tag if (tag and has_card_tags(conn)) else None
    query = _REVIEW_STATE_QUERY_TEMPLATE.format(tag_clause=_TAG_CLAUSE if active_tag else "")
    try:
        with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
            cursor.execute(query, params)
            row = cursor.fetchone()
    except Exception as e:
        logger.info("Combined review-state query unavailable, falling back: %s", e)
        _rollback_quietly(conn)
        streak = get_review_streak_for_user(conn, auth_user_id)
        return (
            get_review_cards_for_user(conn, auth_user_id, exclude_ids, tag=active_tag),
            get_review_stats_for_user(conn, auth_user_id),
            streak["current"] if streak else None,
        )

    card = None
    if row["card_id"] is not None:
        card = {
            "id": row["card_id"],
            "question": row["question"],
            "answer": row["answer"],
            "card_type": row["card_type"],
        }
    # days is NULL for a user with no activity rows at all.
    streak_current = _compute_streaks(list(row["days"] or []), date.today())["current"]
    return card, row, streak_current


def get_all_cards_for_user(conn, auth_user_id: str):
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute("SELECT * FROM cards WHERE user_id = %s ORDER BY due_date", (auth_user_id,))
        return cursor.fetchall()

def update_card_for_user(conn, card_id: int, auth_user_id: str, remembered: bool):
    """Applies a rating to a card. Returns the scheduling change — the new
    interval plus the pre-rating values so the rating can be undone — or
    None when the card doesn't belong to the user."""
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        # FOR UPDATE: rating is read-modify-write, and a simultaneous rating
        # of the same card (web + Telegram) could bump the interval twice.
        cursor.execute("SELECT * FROM cards WHERE id = %s AND user_id = %s FOR UPDATE", (card_id, auth_user_id))
        card = cursor.fetchone()
        if not card:
            return None

        ease_factor, interval = card['ease_factor'], card['interval']
        if remembered:
            interval = min(MAX_INTERVAL_DAYS, max(1, int(interval * ease_factor)))
            ease_factor += EASE_FACTOR_MODIFIER
        else:
            interval = INITIAL_INTERVAL
            ease_factor = max(MIN_EASE_FACTOR, ease_factor - EASE_FACTOR_PENALTY)

        next_due_date = datetime.now() + timedelta(days=interval)
        cursor.execute(
            "UPDATE cards SET due_date = %s, ease_factor = %s, interval = %s WHERE id = %s AND user_id = %s",
            (next_due_date, ease_factor, interval, card_id, auth_user_id)
        )
    conn.commit()
    return {
        "interval": interval,
        "previous": {
            "interval": card["interval"],
            "ease_factor": card["ease_factor"],
            "due_date": card["due_date"],
        },
    }

def restore_card_schedule_for_user(conn, card_id: int, auth_user_id: str, interval: int, ease_factor: float, due_date: datetime) -> bool:
    """Reverts a rating by writing back the scheduling values that
    update_card_for_user returned. User-scoped like every other card write."""
    with conn.cursor() as cursor:
        cursor.execute(
            "UPDATE cards SET due_date = %s, ease_factor = %s, interval = %s WHERE id = %s AND user_id = %s",
            (due_date, ease_factor, interval, card_id, auth_user_id)
        )
        updated = cursor.rowcount > 0
    conn.commit()
    return updated

_CARD_BASE_COLUMNS = ("question", "answer", "due_date", "user_id")


def _card_optional_columns(conn) -> list:
    """The optional card columns this database actually has, in insert order.

    card_type and tags both shipped ahead of their migrations, and branching
    per column would need one INSERT per combination — this collapses that to
    one. Names come from this module, never from input, so the f-string below
    interpolates no user data.
    """
    present = []
    if _check_card_type_column(conn):
        present.append("card_type")
    if has_card_tags(conn):
        present.append("tags")
    return present


def _card_insert_sql(conn, optional: list, bulk: bool) -> str:
    columns = list(_CARD_BASE_COLUMNS) + optional
    values = "%s" if bulk else "(" + ", ".join(["%s"] * len(columns)) + ")"
    return f"INSERT INTO cards ({', '.join(columns)}) VALUES {values}"


def _card_row(question, answer, auth_user_id, optional, card_type, tags) -> tuple:
    extra = {"card_type": card_type, "tags": list(tags or [])}
    return (question, answer, datetime.now(), auth_user_id) + tuple(extra[c] for c in optional)


def create_card_for_user(conn, question: str, answer: str, auth_user_id: str,
                         card_type: str = "basic", tags=None):
    optional = _card_optional_columns(conn)
    with conn.cursor() as cursor:
        cursor.execute(
            _card_insert_sql(conn, optional, bulk=False),
            _card_row(question, answer, auth_user_id, optional, card_type, tags),
        )
    conn.commit()

def get_card_for_user(conn, card_id: int, auth_user_id: str):
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute("SELECT * FROM cards WHERE id = %s AND user_id = %s", (card_id, auth_user_id))
        return cursor.fetchone()

def get_card_by_id(conn, card_id: int):
    """Fetches a card without an ownership check. Only for internal use where
    access is authorized by other means (e.g. the HMAC-signed render page)."""
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute("SELECT * FROM cards WHERE id = %s", (card_id,))
        return cursor.fetchone()

def get_cached_photo_file_id(conn, content_hash: str):
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute(
            "SELECT telegram_file_id FROM telegram_photo_cache WHERE content_hash = %s",
            (content_hash,),
        )
        row = cursor.fetchone()
        return row["telegram_file_id"] if row else None

def cache_photo_file_id(conn, content_hash: str, telegram_file_id: str, card_id: int):
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO telegram_photo_cache (content_hash, telegram_file_id, card_id)
            VALUES (%s, %s, %s)
            ON CONFLICT (content_hash) DO UPDATE SET telegram_file_id = EXCLUDED.telegram_file_id
            """,
            (content_hash, telegram_file_id, card_id),
        )
    conn.commit()

def update_card_content_for_user(conn, card_id: int, auth_user_id: str, question: str, answer: str, tags=None):
    """tags=None leaves them untouched, so callers that don't manage themes
    (and databases without the column) are unaffected."""
    assignments, params = ["question = %s", "answer = %s"], [question, answer]
    if tags is not None and has_card_tags(conn):
        assignments.append("tags = %s")
        params.append(list(tags))
    params += [card_id, auth_user_id]
    with conn.cursor() as cursor:
        cursor.execute(
            f"UPDATE cards SET {', '.join(assignments)} WHERE id = %s AND user_id = %s",
            params,
        )
    conn.commit()

def delete_card_for_user(conn, card_id: int, auth_user_id: str):
    with conn.cursor() as cursor:
        cursor.execute("DELETE FROM cards WHERE id = %s AND user_id = %s", (card_id, auth_user_id))
    conn.commit()

def delete_cards_for_user(conn, card_ids: list, auth_user_id: str) -> int:
    """Deletes the user's cards among card_ids in one statement; ids that
    don't exist or belong to someone else are silently skipped. Returns how
    many were deleted."""
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM cards WHERE id = ANY(%s) AND user_id = %s",
                (list(card_ids), auth_user_id),
            )
            deleted = cursor.rowcount
        conn.commit()
        return deleted
    except Exception:
        conn.rollback()
        raise

def get_card_list_for_user(conn, auth_user_id: str):
    """id + question head for every card, in id order — the shape the
    Telegram /list command renders. Answers (up to 50KB each) are never
    fetched; 500 chars of question is ample for a 64-char preview even with
    cloze markup inflating the raw text."""
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute(
            "SELECT id, LEFT(question, 500) AS question FROM cards WHERE user_id = %s ORDER BY id",
            (auth_user_id,),
        )
        return cursor.fetchall()

def get_random_card_for_user(conn, auth_user_id: str):
    """Fetches a random card from the database for a specific user.

    Uses COUNT + OFFSET instead of ORDER BY RANDOM() for better performance
    on large tables (avoids sorting all rows).
    """
    with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
        cursor.execute("SELECT COUNT(*) FROM cards WHERE user_id = %s", (auth_user_id,))
        count = cursor.fetchone()[0]
        if count == 0:
            return None

        cursor.execute(
            "SELECT * FROM cards WHERE user_id = %s LIMIT 1 OFFSET %s",
            (auth_user_id, random.randint(0, count - 1))
        )
        return cursor.fetchone()

# (table, column) -> (present, probed_at). A column that is there stays there,
# so a hit is final; a miss is re-probed after _COLUMN_RECHECK_SECS so that
# applying a migration shows up on warm serverless instances within a minute
# instead of at the next redeploy.
_column_presence: dict = {}
_COLUMN_RECHECK_SECS = 60

def _has_column(conn, table: str, column: str) -> bool:
    """Whether a column exists, probed once per process while it is there
    and once a minute while it is not.

    Two additive columns have shipped ahead of their migration now
    (cards.card_type, cards.tags), so this is the shared probe rather than a
    global per column.
    """
    key = (table, column)
    state = _column_presence.get(key)
    if state is not None and (state[0] or time.monotonic() - state[1] < _COLUMN_RECHECK_SECS):
        return state[0]
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT 1 FROM information_schema.columns"
            " WHERE table_name = %s AND column_name = %s",
            (table, column),
        )
        present = cursor.fetchone() is not None
    if not present and state is None:
        # Once per process: the reason a feature is hidden belongs in the
        # deploy's logs, not only in a PR description.
        logger.warning("Column %s.%s is missing; the feature it backs stays hidden"
                       " until database.sql is applied", table, column)
    _column_presence[key] = (present, time.monotonic())
    return present

def _check_card_type_column(conn):
    return _has_column(conn, "cards", "card_type")

def has_card_tags(conn) -> bool:
    """Themes are hidden entirely until the tags column exists — same
    best-effort contract as folders and review_activity."""
    try:
        return _has_column(conn, "cards", "tags")
    except Exception as e:
        logger.info("Card tags unavailable: %s", e)
        _rollback_quietly(conn)
        return False

def save_generated_cards_for_user(conn, cards: list, auth_user_id: str):
    optional = _card_optional_columns(conn)
    try:
        with conn.cursor() as cursor:
            extras.execute_values(
                cursor,
                _card_insert_sql(conn, optional, bulk=True),
                [
                    _card_row(card.question, card.answer, auth_user_id, optional,
                              getattr(card, "card_type", "basic"), getattr(card, "tags", None))
                    for card in cards
                ],
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

# --- API Key and Secrets CRUD Functions ---

def save_api_keys_for_user(conn, user_id: str, gemini_api_key: str, anthropic_api_key: str, openai_api_key: str = None):
    """Saves or updates the API keys for a specific user, encrypted at rest.
    Callers pass plaintext (kept-as-is values arrive decrypted from the User
    model), so legacy plaintext rows get encrypted on their next save."""
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE profiles
                SET gemini_api_key = %s, anthropic_api_key = %s, openai_api_key = %s
                WHERE auth_user_id = %s
                """,
                (encrypt_secret(gemini_api_key), encrypt_secret(anthropic_api_key), encrypt_secret(openai_api_key), user_id)
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

def save_secrets_for_user(conn, user_id: str, telegram_chat_id: str):
    """Saves or updates the Telegram chat ID for a specific user."""
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE profiles
                SET telegram_chat_id = %s
                WHERE auth_user_id = %s
                """,
                (telegram_chat_id, user_id)
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

# --- Gamification: streaks & leaderboard ---
# Backed by the standalone review_activity table (one row per user per day,
# see database.sql). Every access is best-effort, mirroring the
# telegram_photo_cache convention: if the table doesn't exist yet, reviews
# keep working and callers get None, which hides the gamification UI.

def _rollback_quietly(conn):
    try:
        conn.rollback()
    except Exception:
        pass


def record_review_activity(conn, auth_user_id: str, remembered: bool):
    """Counts one rated card towards today's activity."""
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO review_activity (user_id, day, reviews, remembered)
                VALUES (%s, CURRENT_DATE, 1, %s)
                ON CONFLICT (user_id, day) DO UPDATE SET
                    reviews = review_activity.reviews + 1,
                    remembered = review_activity.remembered + EXCLUDED.remembered
                """,
                (auth_user_id, 1 if remembered else 0),
            )
        conn.commit()
    except Exception as e:
        logger.info("Review activity tracking unavailable: %s", e)
        _rollback_quietly(conn)


def _compute_streaks(days: list, today: date) -> dict:
    """Streak stats from a DESCENDING list of distinct activity dates.

    The current streak counts back from today — or from yesterday when today
    has no activity yet, in which case the streak is alive but at risk.
    """
    current = 0
    if days and (today - days[0]).days <= 1:
        current = 1
        for day, previous_day in zip(days, days[1:]):
            if (day - previous_day).days == 1:
                current += 1
            else:
                break
    longest = run = 1 if days else 0
    for day, previous_day in zip(days, days[1:]):
        run = run + 1 if (day - previous_day).days == 1 else 1
        longest = max(longest, run)
    return {
        "current": current,
        "longest": longest,
        "reviewed_today": bool(days) and days[0] == today,
    }


def get_review_streak_for_user(conn, auth_user_id: str):
    """Returns the user's streak dict, or None when tracking is unavailable."""
    try:
        # Name the cursor factory rather than inheriting the connection's:
        # positional row access silently breaks on a dict-cursor connection,
        # and the except below would report that as "tracking unavailable".
        with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
            cursor.execute(
                "SELECT day FROM review_activity WHERE user_id = %s ORDER BY day DESC",
                (auth_user_id,),
            )
            days = [row["day"] for row in cursor.fetchall()]
    except Exception as e:
        logger.info("Review activity tracking unavailable: %s", e)
        _rollback_quietly(conn)
        return None
    return _compute_streaks(days, date.today())


def get_review_heatmap_for_user(conn, auth_user_id: str, days: int = 371, forecast_days: int = 63):
    """Daily review counts for the last `days` days plus a due-load forecast
    (cards becoming due within `forecast_days` after today), for the stats
    heatmap. Both defaults cover the grid stats.html renders — 52 weeks back
    and 8 weeks ahead, each stretched to whole Mon-Sun weeks (+6 days) — so
    the query never scans past what the page can show. Returns None when
    activity tracking is unavailable, like the other gamification helpers."""
    try:
        # Explicit cursor factory: positional row access silently breaks on a
        # dict-cursor connection, which the except below would misreport as
        # "tracking unavailable".
        with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
            cursor.execute(
                """
                SELECT day, reviews, remembered FROM review_activity
                WHERE user_id = %s AND day >= CURRENT_DATE - %s
                ORDER BY day
                """,
                (auth_user_id, days),
            )
            activity = [
                {"day": r["day"].isoformat(), "reviews": r["reviews"], "remembered": r["remembered"]}
                for r in cursor.fetchall()
            ]
            # Plain timestamp comparisons (not `due_date::date > CURRENT_DATE`)
            # so the (user_id, due_date) index stays usable.
            cursor.execute(
                """
                SELECT due_date::date AS day, COUNT(*) AS due FROM cards
                WHERE user_id = %s
                  AND due_date >= CURRENT_DATE + 1
                  AND due_date < CURRENT_DATE + 1 + %s
                GROUP BY due_date::date
                ORDER BY day
                """,
                (auth_user_id, forecast_days),
            )
            forecast = [
                {"day": r["day"].isoformat(), "due": r["due"]}
                for r in cursor.fetchall()
            ]
    except Exception as e:
        logger.info("Review activity tracking unavailable: %s", e)
        _rollback_quietly(conn)
        return None
    return {"activity": activity, "forecast": forecast, "today": date.today().isoformat()}


def _leaderboard_name(username, is_me: bool) -> str:
    """Only your own row shows your email's local part. Everyone else is
    reduced to an initial: with open signup the local part is a stranger's
    personal data (often a real name), and the board still reads as "you
    against the field"."""
    local = (username or "anonymous").split("@")[0]
    return local if is_me else f"{local[:1] or '?'}…"


def get_leaderboard(conn, auth_user_id: str, days: int = 30, limit: int = 10):
    """Most active reviewers over the last `days` days, or None when
    unavailable. Names go through _leaderboard_name: full local part for the
    caller, an initial for everyone else."""
    try:
        with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
            cursor.execute(
                """
                SELECT a.user_id, SUM(a.reviews) AS reviews, p.username
                FROM review_activity a
                LEFT JOIN profiles p ON p.auth_user_id = a.user_id
                WHERE a.day >= CURRENT_DATE - %s
                GROUP BY a.user_id, p.username
                ORDER BY reviews DESC, a.user_id
                LIMIT %s
                """,
                (days, limit),
            )
            rows = cursor.fetchall()
    except Exception as e:
        logger.info("Review activity tracking unavailable: %s", e)
        _rollback_quietly(conn)
        return None

    # Streaks for the whole board from one activity query, not one per row —
    # this renders on every home-page load. Guarded separately because the
    # streaks are decoration: if only this query fails, the board renders
    # with zero streaks instead of vanishing. Global DESC order keeps each
    # user's day list DESC, as _compute_streaks expects.
    activity = {}
    if rows:
        try:
            with conn.cursor(cursor_factory=extras.DictCursor) as cursor:
                cursor.execute(
                    "SELECT user_id, day FROM review_activity WHERE user_id = ANY(%s) ORDER BY day DESC",
                    ([row["user_id"] for row in rows],),
                )
                for r in cursor.fetchall():
                    activity.setdefault(r["user_id"], []).append(r["day"])
        except Exception as e:
            logger.info("Streaks unavailable, rendering leaderboard without them: %s", e)
            _rollback_quietly(conn)
    today = date.today()
    board = []
    for row in rows:
        is_me = str(row["user_id"]) == str(auth_user_id)
        board.append({
            "name": _leaderboard_name(row["username"], is_me),
            "reviews": row["reviews"],
            "streak": _compute_streaks(activity.get(row["user_id"], []), today)["current"],
            "is_me": is_me,
        })
    return board
