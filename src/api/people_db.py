"""
Where faces, the names given to them and each person's cover are kept: a SQLite file in the storage
volume, shared by the web app and the worker that finds faces.  Imports nothing from the api
package, since workers load this by itself without starting a web app.
"""
import hashlib
import os
import sqlite3
import time
from collections import Counter

import numpy as np

PATH = os.getenv('PEOPLE_DB', '/storage/people.db')
EMBEDDING_SIZE = 512
# below these, a face isn't good enough to compare or to offer for naming, from a test on photos
# from 2025 where most of those below were blurs, the backs of heads and things that aren't faces
MIN_SCORE = 0.7
MIN_PIXELS = 30
# how alike two faces have to be, out of 1, to start out in the same group, and how many of a new
# face's closest faces get a say in which group it goes in.  It's easier to name several groups for
# a person than to untangle two people in one
CLUSTER_SIMILARITY = 0.5
CLUSTER_NEIGHBOURS = 10
# a new face is given a name only when its group and its closest named faces in other photos both
# say who it is.  Hiding the names given by hand in each naming, this named 77% of faces from 2024
# on, and 3 of those 1,947 were wrong; older photos fare worse, mostly by mixing up Lucy and Jane
NAME_GROUP_FACES = 5
NAME_GROUP_SHARE = 0.95
NAME_NEIGHBOURS = 10
NAME_SIMILARITY = 0.45
NAME_VOTES = 6
NAME_VOTE_SHARE = 0.9
# faces from two frames of a video are taken to be the same person at this similarity, and a person
# in a video is named only when the faces of at least this many frames are each named
# them by the rule for photos' faces, and none is named anyone else.  On a sample of 200 videos, half
# the people named from one frame had no other frame named at all
VIDEO_SIMILARITY = 0.5
VIDEO_NAMED_FRAMES = 2
# how many video faces are compared with the library's at once, which takes about 300MB
VIDEO_BATCH = 1000
# who a face is when it's been looked at and isn't anyone worth naming
NOBODY = ''
# someone said to be in a photo without a face to go on, such as one turned away, is kept as a face
# with no box and this score, so that it's never compared or offered for naming either
TAGGED_FACE_SCORE = 0.0
# how to tell those faces apart, as found faces always have a size
TAGGED = 'faces.width = 0'
# a dog, once it's been given a name, is kept as a face with this score: below what faces need to
# be compared or offered for naming, so it never joins a group of faces or a comparison of them
DOG_FACE_SCORE = 0.5
SCHEMA = """
    CREATE TABLE IF NOT EXISTS faces (
        id TEXT PRIMARY KEY,
        -- as bytes, since a file's name on disk needn't be valid text
        photo_id BLOB NOT NULL,
        path BLOB NOT NULL,
        -- how far the copy this was found in had been turned, which the box is a fraction of
        rotation INTEGER NOT NULL,
        left REAL NOT NULL,
        top REAL NOT NULL,
        width REAL NOT NULL,
        height REAL NOT NULL,
        score REAL NOT NULL,
        pixels REAL NOT NULL,
        norm REAL NOT NULL,
        -- which faces look alike; null for one too poor to compare
        cluster INTEGER
    );
    CREATE INDEX IF NOT EXISTS faces_photo ON faces (photo_id);
    CREATE INDEX IF NOT EXISTS faces_cluster ON faces (cluster);
    -- 512-float face embeddings kept apart from faces so metadata queries don't read them off disk
    CREATE TABLE IF NOT EXISTS face_embeddings (
        face_id TEXT PRIMARY KEY,
        embedding BLOB NOT NULL
    );
    -- photos that have been looked at, including those with no faces
    CREATE TABLE IF NOT EXISTS scanned (photo_id BLOB PRIMARY KEY, faces INTEGER NOT NULL, at INTEGER NOT NULL);
    -- who a face is; '' for one looked at and not worth naming.  A face with no row is undecided
    CREATE TABLE IF NOT EXISTS names (face_id TEXT PRIMARY KEY, name TEXT NOT NULL, at INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS names_name ON names (name);
    -- every change to a name, in case one needs working out afterwards
    CREATE TABLE IF NOT EXISTS name_history (face_id TEXT NOT NULL, name TEXT, at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS covers (name TEXT PRIMARY KEY, face_id TEXT NOT NULL);
    -- faces someone has looked at because they seemed to be someone else, and settled
    CREATE TABLE IF NOT EXISTS checked_faces (face_id TEXT PRIMARY KEY, at INTEGER NOT NULL);
    -- unnamed faces someone has said aren't this person, though they look like them
    CREATE TABLE IF NOT EXISTS not_person (face_id TEXT NOT NULL, name TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (face_id, name));
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    -- people marked as family, so /people can show only them and leave friends out
    CREATE TABLE IF NOT EXISTS family (name TEXT PRIMARY KEY);
    -- each person's mom and dad, as slot 'mom' or 'dad', from which their other relatives are worked out
    CREATE TABLE IF NOT EXISTS parents (name TEXT NOT NULL, slot TEXT NOT NULL, parent TEXT NOT NULL, PRIMARY KEY (name, slot));
    -- photos not to show faces from, as hidden and deleted ones are only known to the main index
    CREATE TABLE IF NOT EXISTS hidden_photos (photo_id BLOB PRIMARY KEY);
    -- dogs and cats found in photos, as fractions of the copy looked at, described by DINOv2.  Cats
    -- are only kept as what dogs aren't.  A dog's id is the id of the face it becomes once named,
    -- and one with no face is still undecided
    CREATE TABLE IF NOT EXISTS animals (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        photo_id BLOB NOT NULL,
        path BLOB NOT NULL,
        rotation INTEGER NOT NULL,
        left REAL NOT NULL,
        top REAL NOT NULL,
        width REAL NOT NULL,
        height REAL NOT NULL,
        score REAL NOT NULL,
        pixels REAL NOT NULL,
        embedding BLOB NOT NULL
    );
    CREATE INDEX IF NOT EXISTS animals_photo ON animals (photo_id);
    CREATE TABLE IF NOT EXISTS animals_scanned (photo_id BLOB PRIMARY KEY, animals INTEGER NOT NULL, at INTEGER NOT NULL);
    -- faces in frames taken from videos, a few seconds apart.  They're kept apart from photos' faces so
    -- that many frames of one moment don't swamp the groups, and are only ever named automatically.
    -- person is which of the video's people a face is, by how alike its faces are, and null for one too
    -- poor to compare
    CREATE TABLE IF NOT EXISTS video_faces (
        id TEXT PRIMARY KEY,
        video_id BLOB NOT NULL,
        -- seconds into the video
        at REAL NOT NULL,
        rotation INTEGER NOT NULL,
        left REAL NOT NULL,
        top REAL NOT NULL,
        width REAL NOT NULL,
        height REAL NOT NULL,
        score REAL NOT NULL,
        pixels REAL NOT NULL,
        norm REAL NOT NULL,
        embedding BLOB NOT NULL,
        person INTEGER
    );
    CREATE INDEX IF NOT EXISTS video_faces_video ON video_faces (video_id);
    CREATE TABLE IF NOT EXISTS videos_scanned (video_id BLOB PRIMARY KEY, faces INTEGER NOT NULL, at INTEGER NOT NULL);
    -- who each of a video's people is, worked out again from the names in photos as those change
    CREATE TABLE IF NOT EXISTS video_names (video_id BLOB NOT NULL, person INTEGER NOT NULL, name TEXT NOT NULL, PRIMARY KEY (video_id, person));
    CREATE INDEX IF NOT EXISTS video_names_name ON video_names (name);
"""


def _migrate(connection):
    # Move inline faces.embedding blobs into face_embeddings on databases created before the split
    if 'embedding' not in {row[1] for row in connection.execute('PRAGMA table_info(faces)')}:
        return
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        if 'embedding' not in {row[1] for row in connection.execute('PRAGMA table_info(faces)')}:
            return
        connection.execute(
            """
            INSERT OR IGNORE INTO face_embeddings (face_id, embedding)
            SELECT id, embedding FROM faces
            WHERE embedding IS NOT NULL AND width > 0 AND norm > 0
            """
        )
        connection.execute('ALTER TABLE faces DROP COLUMN embedding')


def connect(path=None):
    # long enough to wait out the worker, which only ever holds the file for one small write
    connection = sqlite3.connect(path or PATH, timeout=60)
    if connection.execute('PRAGMA page_count').fetchone()[0] == 0:
        # 2 KB embeddings waste nearly half of every 4 KB page; 16 KB pages pack 7 rows per page
        connection.execute('PRAGMA page_size=16384')
    connection.execute('PRAGMA journal_mode=WAL')
    connection.execute('PRAGMA synchronous=NORMAL')
    connection.executescript(SCHEMA)
    _migrate(connection)
    return connection


def to_db(text):
    return text.encode('utf-8', 'surrogateescape')


def from_db(value):
    return value.decode('utf-8', 'surrogateescape')


def face_id(photo_id, face):
    # the same photo and box always gets the same id, so that finding it again changes nothing
    box = f"{face['left']:.5f} {face['top']:.5f} {face['width']:.5f} {face['height']:.5f}"
    return hashlib.sha1(to_db(photo_id) + box.encode()).hexdigest()[:32]


def embedding_from_db(value):
    return np.frombuffer(value, dtype=np.float32)


def save_photo(connection, photo, found):
    """
    A photo's faces and that it's been looked at, together, so that a crash can't leave half of it
    """
    rows = [(face_id(photo['id'], face), face) for face in found]
    with connection:
        connection.executemany(
            """
            INSERT OR IGNORE INTO faces
                (id, photo_id, path, rotation, left, top, width, height, score, pixels, norm)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    fid,
                    to_db(photo['id']),
                    to_db(photo['path']),
                    photo['rotation'],
                    face['left'],
                    face['top'],
                    face['width'],
                    face['height'],
                    face['score'],
                    face['pixels'],
                    face['norm']
                )
                for fid, face in rows
            ]
        )
        connection.executemany(
            'INSERT OR IGNORE INTO face_embeddings (face_id, embedding) VALUES (?, ?)',
            [(fid, face['embedding'].tobytes()) for fid, face in rows]
        )
        connection.execute(
            'INSERT OR REPLACE INTO scanned (photo_id, faces, at) VALUES (?, ?, ?)',
            (to_db(photo['id']), len(found), int(time.time()))
        )


def scanned_photos(connection):
    return {from_db(row[0]) for row in connection.execute('SELECT photo_id FROM scanned')}


def _usable_where():
    return f"score >= {MIN_SCORE} AND pixels >= {MIN_PIXELS}"


def attach_new_faces(connection):
    """
    Puts each new face in the group its closest faces are mostly in, or a group of its own, and returns
    their ids.  Groups
    are worked out for the whole library once, by scripts/cluster_people.py, and only added to here:
    that's slow enough on a NAS that it can't be done again every time something changes
    """
    new = connection.execute(
        f"""
        SELECT faces.id, face_embeddings.embedding
        FROM faces JOIN face_embeddings ON face_embeddings.face_id = faces.id
        WHERE faces.cluster IS NULL AND {_usable_where()}
        """
    ).fetchall()
    if not new:
        return []
    rows = connection.execute(
        """
        SELECT faces.cluster, face_embeddings.embedding
        FROM faces JOIN face_embeddings ON face_embeddings.face_id = faces.id
        WHERE faces.cluster IS NOT NULL
        """
    ).fetchall()
    count = len(rows)
    known = np.empty((count + len(new), EMBEDDING_SIZE), dtype=np.float32)
    clusters = np.empty(count + len(new), dtype=np.int64)
    for place, (cluster, embedding) in enumerate(rows):
        known[place] = embedding_from_db(embedding)
        clusters[place] = cluster
    next_cluster = int(clusters[:count].max()) + 1 if count else 1
    chosen = []
    for face_id, embedding in new:
        vector = embedding_from_db(embedding)
        similar = known[:count] @ vector
        nearest = np.argpartition(-similar, min(CLUSTER_NEIGHBOURS, count - 1))[:CLUSTER_NEIGHBOURS] if count else []
        votes = {}
        for place in nearest:
            if similar[place] >= CLUSTER_SIMILARITY:
                votes[int(clusters[place])] = votes.get(int(clusters[place]), 0) + float(similar[place])
        if votes:
            cluster = max(votes, key=votes.get)
        else:
            cluster = next_cluster
            next_cluster += 1
        known[count] = vector
        clusters[count] = cluster
        count += 1
        chosen.append((cluster, face_id))
    with connection:
        connection.executemany('UPDATE faces SET cluster = ? WHERE id = ?', chosen)
    return [face_id for _, face_id in chosen]


def record_names(connection, rows):
    """
    Gives faces names, as (face id, name), and keeps a note of each
    """
    now = time.time_ns()
    with connection:
        connection.executemany('INSERT OR REPLACE INTO names (face_id, name, at) VALUES (?, ?, ?)', [(face_id, name, now) for face_id, name in rows])
        connection.executemany('INSERT INTO name_history (face_id, name, at) VALUES (?, ?, ?)', [(face_id, name, now) for face_id, name in rows])


def name_new_faces(connection, face_ids):
    """
    Names those of these faces that are clearly someone already named, going by their group and their
    closest named faces in other photos, and returns how many were named.  Leaves alone faces that
    already have a name or have been said not to be that person, and a name already in the photo,
    since nobody is in a photo twice
    """
    if not face_ids:
        return 0
    rows = connection.execute(
        f"""
        SELECT faces.id, faces.photo_id, faces.cluster, COALESCE(names.name, ''), face_embeddings.embedding
        FROM faces
        JOIN face_embeddings ON face_embeddings.face_id = faces.id
        LEFT JOIN names ON names.face_id = faces.id
        WHERE {_usable_where()} AND (names.name IS NULL OR names.name <> ?)
            AND faces.photo_id NOT IN (SELECT photo_id FROM hidden_photos)
        """,
        (NOBODY,)
    ).fetchall()
    places = {row[0]: place for place, row in enumerate(rows)}
    who = np.array([row[3] for row in rows], dtype=object)
    photo_numbers = {}
    photos = np.array([photo_numbers.setdefault(row[1], len(photo_numbers)) for row in rows])
    clusters = np.array([-1 if row[2] is None else row[2] for row in rows])
    named = np.flatnonzero(who != '')
    new = [places[face_id] for face_id in face_ids if face_id in places and who[places[face_id]] == '']
    if not new or len(named) < NAME_NEIGHBOURS:
        return 0
    embeddings = np.frombuffer(b''.join(row[4] for row in rows), dtype=np.float32).reshape(-1, EMBEDDING_SIZE)
    group_names = {}
    for place in named:
        group_names.setdefault(clusters[place], Counter())[who[place]] += 1
    refused = {}
    for face_id, name in connection.execute('SELECT face_id, name FROM not_person'):
        refused.setdefault(face_id, set()).add(name)
    in_photo = {}
    for place in named:
        in_photo.setdefault(photos[place], set()).add(who[place])
    similar = embeddings[new] @ embeddings[named].T
    similar[photos[new][:, None] == photos[named]] = -1
    closest = np.argpartition(-similar, NAME_NEIGHBOURS - 1, axis=1)[:, :NAME_NEIGHBOURS]
    chosen = []
    for row, place in enumerate(new):
        counts = group_names.get(clusters[place]) if clusters[place] >= 0 else None
        if not counts:
            continue
        name, count = counts.most_common(1)[0]
        if count < NAME_GROUP_FACES or count < NAME_GROUP_SHARE * sum(counts.values()):
            continue
        votes, weights = 0, Counter()
        for neighbour in closest[row]:
            weight = similar[row, neighbour]
            if weight >= NAME_SIMILARITY:
                weights[who[named[neighbour]]] += weight
                votes += who[named[neighbour]] == name
        if votes < NAME_VOTES or weights[name] < NAME_VOTE_SHARE * sum(weights.values()):
            continue
        if name in in_photo.get(photos[place], ()) or name in refused.get(rows[place][0], ()):
            continue
        in_photo.setdefault(photos[place], set()).add(name)
        chosen.append((rows[place][0], name))
    record_names(connection, chosen)
    return len(chosen)


def _video_people(found):
    """
    Which of a video's faces are the same person, as a number for each usable face and None for the
    rest.  The most alike faces are joined first, and never two from the same frame, as nobody is in
    a frame twice
    """
    usable = [place for place, face in enumerate(found) if face['score'] >= MIN_SCORE and face['pixels'] >= MIN_PIXELS]
    people = [None] * len(found)
    if not usable:
        return people
    vectors = np.stack([found[place]['embedding'] for place in usable])
    similar = vectors @ vectors.T
    parent = list(range(len(usable)))
    frames = {each: {found[place]['at']} for each, place in enumerate(usable)}

    def root(each):
        while parent[each] != each:
            parent[each] = parent[parent[each]]
            each = parent[each]
        return each
    pairs = sorted(
        ((similar[first, second], first, second)
         for first in range(len(usable)) for second in range(first + 1, len(usable))
         if similar[first, second] >= VIDEO_SIMILARITY),
        reverse=True
    )
    for _, first, second in pairs:
        first, second = root(first), root(second)
        if first == second or frames[first] & frames[second]:
            continue
        parent[second] = first
        frames[first] |= frames.pop(second)
    numbers = {}
    for each, place in enumerate(usable):
        people[place] = numbers.setdefault(root(each), len(numbers))
    return people


def save_video(connection, video, found):
    """
    A video's faces, each with when in the video it was found, and that it's been looked at, together
    """
    people = _video_people(found)
    with connection:
        connection.executemany(
            """
            INSERT OR IGNORE INTO video_faces
                (id, video_id, at, rotation, left, top, width, height, score, pixels, norm, embedding, person)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    face_id(f"{video['id']}@{face['at']:.3f}", face),
                    to_db(video['id']),
                    face['at'],
                    video['rotation'],
                    face['left'],
                    face['top'],
                    face['width'],
                    face['height'],
                    face['score'],
                    face['pixels'],
                    face['norm'],
                    face['embedding'].tobytes(),
                    person
                )
                for face, person in zip(found, people)
            ]
        )
        connection.execute(
            'INSERT OR REPLACE INTO videos_scanned (video_id, faces, at) VALUES (?, ?, ?)',
            (to_db(video['id']), len(found), int(time.time()))
        )


def scanned_videos(connection):
    return {from_db(row[0]) for row in connection.execute('SELECT video_id FROM videos_scanned')}


def import_videos(connection, path):
    """
    Adds the video faces in another file like this one, such as from a first scan on a faster computer
    """
    connection.execute('ATTACH DATABASE ? AS other', (path,))
    try:
        with connection:
            connection.execute('INSERT OR IGNORE INTO video_faces SELECT * FROM other.video_faces')
            connection.execute('INSERT OR IGNORE INTO videos_scanned SELECT * FROM other.videos_scanned')
    finally:
        connection.execute('DETACH DATABASE other')


def _name_by_photo_rule(similar, clusters, named, who, group_names):
    """
    What the rule for naming new photos' faces calls a video face, from how alike it is to each usable
    face in photos, or NOBODY
    """
    nearest = np.argpartition(-similar, CLUSTER_NEIGHBOURS - 1)[:CLUSTER_NEIGHBOURS]
    votes = Counter()
    for place in nearest:
        if similar[place] >= CLUSTER_SIMILARITY:
            votes[clusters[place]] += float(similar[place])
    counts = group_names.get(max(votes, key=votes.get)) if votes else None
    if not counts:
        return NOBODY
    name, count = counts.most_common(1)[0]
    if count < NAME_GROUP_FACES or count < NAME_GROUP_SHARE * sum(counts.values()):
        return NOBODY
    similar_named = similar[named]
    closest = np.argpartition(-similar_named, NAME_NEIGHBOURS - 1)[:NAME_NEIGHBOURS]
    votes, weights = 0, Counter()
    for place in closest:
        weight = float(similar_named[place])
        if weight >= NAME_SIMILARITY:
            weights[who[named[place]]] += weight
            votes += who[named[place]] == name
    if votes < NAME_VOTES or weights[name] < NAME_VOTE_SHARE * sum(weights.values()):
        return NOBODY
    return name


def name_videos(connection, video_ids=None):
    """
    Works out who the people in these videos are, or in every video, from the names faces in photos
    have now, and returns how many were named.  A person is named when the faces of at least
    VIDEO_NAMED_FRAMES frames are each named them by the rule for photos, and no frame says otherwise;
    and nobody is named twice in one video
    """
    rows = connection.execute(
        f"""
        SELECT faces.cluster, COALESCE(names.name, ''), face_embeddings.embedding
        FROM faces
        JOIN face_embeddings ON face_embeddings.face_id = faces.id
        LEFT JOIN names ON names.face_id = faces.id
        WHERE {_usable_where()} AND faces.cluster IS NOT NULL AND (names.name IS NULL OR names.name <> ?)
            AND faces.photo_id NOT IN (SELECT photo_id FROM hidden_photos)
        """,
        (NOBODY,)
    ).fetchall()
    clusters = np.array([row[0] for row in rows])
    who = np.array([row[1] for row in rows], dtype=object)
    named = np.flatnonzero(who != '')
    group_names = {}
    for place in named:
        group_names.setdefault(clusters[place], Counter())[who[place]] += 1
    embeddings = np.frombuffer(b''.join(row[2] for row in rows), dtype=np.float32).reshape(-1, EMBEDDING_SIZE)
    del rows
    # only people seen in enough frames could be named
    chosen = 'video_id IN (SELECT video_id FROM chosen_videos)' if video_ids is not None else 'true'
    with connection:
        connection.execute('CREATE TEMP TABLE IF NOT EXISTS chosen_videos (video_id BLOB PRIMARY KEY)')
        connection.execute('DELETE FROM chosen_videos')
        connection.executemany('INSERT OR IGNORE INTO chosen_videos VALUES (?)', [(to_db(each),) for each in video_ids or []])
    faces = connection.execute(
        f"""
        SELECT video_id, person, embedding FROM video_faces
        WHERE person IS NOT NULL AND {chosen} AND (video_id, person) IN (
            SELECT video_id, person FROM video_faces WHERE person IS NOT NULL AND {chosen}
            GROUP BY video_id, person HAVING COUNT(*) >= ?
        )
        """,
        (VIDEO_NAMED_FRAMES,)
    ).fetchall()
    found = {}
    if len(named) >= max(NAME_NEIGHBOURS, CLUSTER_NEIGHBOURS) and faces:
        for start in range(0, len(faces), VIDEO_BATCH):
            part = faces[start:start + VIDEO_BATCH]
            vectors = np.frombuffer(b''.join(row[2] for row in part), dtype=np.float32).reshape(-1, EMBEDDING_SIZE)
            similar = vectors @ embeddings.T
            for row, (video_id, person, _) in enumerate(part):
                name = _name_by_photo_rule(similar[row], clusters, named, who, group_names)
                found.setdefault((video_id, person), Counter())[name] += 1
    chosen_names = []
    taken = {}
    # the person with the most frames named first, should two in a video be named the same
    for (video_id, person), counts in sorted(found.items(), key=lambda item: item[1][NOBODY] - item[1].total()):
        names = [name for name in counts if name != NOBODY]
        if len(names) != 1 or counts[names[0]] < VIDEO_NAMED_FRAMES:
            continue
        if names[0] in taken.setdefault(video_id, set()):
            continue
        taken[video_id].add(names[0])
        chosen_names.append((video_id, person, names[0]))
    with connection:
        connection.execute(f'DELETE FROM video_names WHERE {chosen}')
        connection.executemany('INSERT INTO video_names (video_id, person, name) VALUES (?, ?, ?)', chosen_names)
        connection.execute('DELETE FROM chosen_videos')
    return len(chosen_names)
