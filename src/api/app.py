import asyncio
import csv
import gzip
import io
import os
import datetime
import hashlib
import itertools
import json
import logging
import re
from contextlib import asynccontextmanager
from typing import Literal
from urllib.parse import quote, urlencode

from fastapi import Depends, FastAPI, Query, Request, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from api import duplicates, exif, exports, faces, info, movies, people, places, scans, tags, thumbs, trash


@asynccontextmanager
async def lifespan(app):
    try:
        people.carry_over_old_names()
    except Exception as e:
        logger.warning(f"Can't carry over old names: {e}")
    try:
        update_hidden_faces()
    except Exception as e:
        logger.warning(f"Can't update hidden faces: {e}")
    task = asyncio.create_task(check_photos_after_scans())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(APP_DIR, "static")
TEMPLATES_DIR = os.path.join(APP_DIR, "templates")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=TEMPLATES_DIR)
# for a person's Edit panel, which is on more than one page
templates.env.globals['is_family'] = lambda name: name in people.family()
templates.env.globals['family_of'] = lambda name: {'parents': people.parents_of(name), **people.relatives(name)}
# for the picture on a person's filter chip
templates.env.globals['person_cover'] = lambda name: people.cover_face(name) if people.available() else None
# for suggesting tags wherever photos can be tagged
templates.env.globals['tag_names'] = tags.names
templates.env.globals['earliest_year'] = exif.LIBRARY_EARLIEST_YEAR
templates.env.globals['look_query'] = lambda photo: look_query(photo)
# whether an export made from the library's selection can be published straight away
templates.env.globals['can_publish'] = exports.can_publish


@app.middleware("http")
async def _check_static_files(request: Request, call_next):
    # without this, Safari went on using the stylesheet from before a deploy until a hard refresh.
    # Asking each time costs a quick "not modified" answer.  What's vendored never changes
    response = await call_next(request)
    path = request.url.path
    if path.startswith('/static/') and not path.startswith('/static/vendor/'):
        response.headers['Cache-Control'] = 'no-cache'
    return response


exif.load_csv()
scans.start_scheduler()
ReviewStatus = Literal['unreviewed', 'rejected', 'reviewed']
logger = logging.getLogger('uvicorn.error')
# lets a browser reuse a photo instead of having the NAS read and convert it again
IMAGE_CACHE_HEADERS = {'Cache-Control': 'private, max-age=86400'}
Rotation = Literal[0, 90, 180, 270]
# how many photos from other dates fill in a frame with too few from around today
KIOSK_STAND_INS = 200
# how many days before today count as recent.  The kiosk shows photos from then without waiting
# for them to be approved, up to a limit for the odd day with hundreds of photos
KIOSK_RECENT_DAYS = 3
KIOSK_RECENT_PHOTOS = 200
# how often to see whether a scan has finished, leaving photos to check for faces
SCAN_RESULT_POLL_SECS = 60


def page_build():
    # the same in every worker and across restarts, so that a page only reloads for a real change
    digest = hashlib.sha1()
    for directory in (STATIC_DIR, TEMPLATES_DIR):
        for folder, folders, names in sorted(os.walk(directory)):
            for name in sorted(names):
                with open(os.path.join(folder, name), 'rb') as fh:
                    digest.update(fh.read())
    return digest.hexdigest()


PAGE_BUILD = page_build()


def rotation_param(rotate: int = 0):
    if rotate not in (0, 90, 180, 270):
        raise HTTPException(status_code=422, detail="rotate must be 0, 90, 180 or 270")
    return rotate


def look_query(photo):
    # what to add to an image's address to show a photo turned and enhanced as it's been set to be
    look = urlencode({
        **({'rotate': photo['rotation']} if photo.get('rotation') else {}),
        **({'enhance': 1} if photo.get('enhanced') else {})
    })
    return f"?{look}" if look else ''


def library_path(path):
    normalized = os.path.normpath(path)
    if not normalized.startswith(f"{exif.LIBRARY_ROOT}/") or exif.is_hidden_path(normalized):
        raise HTTPException(status_code=404)
    return normalized


def cached_image(make, path, rotation, enhanced=False):
    path = library_path(path)
    try:
        cached = make(path, rotation, enhanced)
    except Exception as e:
        # decoders each raise their own errors; pages show a placeholder or move on instead
        logger.warning(f"Can't make an image from {path}: {e}")
        raise HTTPException(status_code=404, detail="Image not available")
    return FileResponse(cached, media_type='image/jpeg', headers=IMAGE_CACHE_HEADERS)


def date_filter(date, all_years):
    # the DateTimeOriginal prefix for a date; no date means the whole library
    if date is None:
        return ''
    if all_years:
        return f"%{date.month:02d}:{date.day:02d} "
    return f"{date.year:04d}:{date.month:02d}:{date.day:02d} "


def recent_range(days):
    # today and the days before it, as exif.RECENT_FILTER takes them
    if not days:
        return None
    today = datetime.date.today()
    first = today - datetime.timedelta(days=days)
    after = today + datetime.timedelta(days=1)
    return first.strftime('%Y:%m:%d'), after.strftime('%Y:%m:%d')


def review_url(date, all_years, status='unreviewed', kiosk=None, recent_days=0):
    params = {'status': status}
    if date:
        params.update(date=date.isoformat(), all_years=str(all_years).lower())
    if recent_days:
        params['recent_days'] = recent_days
    # the kiosk's own query string, so that reviewing can return to the same slideshow
    if kiosk is not None:
        params['kiosk'] = kiosk
    return f"/review?{urlencode(params)}"


def sample_across_years(pics, n):
    """
    A random n photos, taking turns between years, so that a date isn't dominated by
    whichever years happen to have the most photos
    """
    shuffled = pics.sample(frac=1)
    turn = shuffled.groupby(shuffled['DateTimeOriginal'].str[:4]).cumcount()
    return shuffled.assign(turn=turn).sort_values('turn', kind='stable').head(n).drop(columns='turn')


@app.get("/api/ping")
async def _ping():
    return "pong"


@app.get("/api/reload")
async def _reload():
    exif.load_csv()
    return f"Last modified: {exif.last_modified()}"


@app.get("/api/scan")
async def _scan_status():
    indexed_photos = exif.count()
    return {
        **scans.status(hidden_paths=exif.hidden_paths()),
        'indexed_photos': indexed_photos,
        'indexed_movies': len(movies.clips()),
        'reviews': exif.review_counts()
    }


@app.post("/api/scan")
async def _start_scan(full: bool = False):
    if not scans.start(full):
        raise HTTPException(status_code=409, detail="A scan is already running")
    return "started"


@app.delete("/api/scan")
async def _cancel_scan():
    if not scans.cancel():
        raise HTTPException(status_code=409, detail="No scan that can be cancelled from here")
    return "cancelling"


@app.put("/api/scan/schedule")
async def _set_scan_schedule(
    hours: int,
    at: str = Query(default=None, pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
):
    if hours < 0:
        raise HTTPException(status_code=422, detail="hours can't be negative")
    scans.set_schedule(hours, at)
    return scans.next_scan()


@app.get("/api/hidden-tags")
async def _hidden_tags_status():
    return tags.hidden_status()


@app.post("/api/hidden-tags/reveal")
async def _reveal_hidden_tags():
    if not tags.configured_hidden_tags():
        raise HTTPException(status_code=404, detail="No hidden tags configured")
    status = tags.reveal_hidden()
    exif._load_hidden_tags(force_reload=True)
    update_hidden_faces()
    return status


@app.post("/api/hidden-tags/hide")
async def _hide_hidden_tags():
    if not tags.configured_hidden_tags():
        raise HTTPException(status_code=404, detail="No hidden tags configured")
    status = tags.hide_now()
    exif._load_hidden_tags(force_reload=True)
    update_hidden_faces()
    return status


@app.get("/manage")
async def _manage(request: Request):
    return templates.TemplateResponse(request=request, name="manage.html")


class RestoreRequest(BaseModel):
    files: list[str]


@app.delete("/api/image{path:path}")
async def _delete_image(path: str, every_copy: bool = False):
    path = library_path(path)
    # found here on the event loop, the only place the index's connection is used
    paths = exif.copies_of(path) if every_copy else [path]
    return await run_in_threadpool(discard_photo, path, paths)


def discard_photo(path, paths):
    files = [moved for each in paths for moved in trash.discard(each)]
    exif.record_deleted({path, *files})
    return {'files': files}


@app.post("/api/restore")
async def _restore_images(request: RestoreRequest):
    restored = await run_in_threadpool(trash.restore, [library_path(f) for f in request.files])
    if not restored:
        raise HTTPException(status_code=404, detail="Nothing to restore")
    exif.record_restored(restored)
    # one deleted before the last scan has dropped out of the index until the next one
    return {'files': restored, 'indexed': exif.indexed(restored)}


@app.get("/api/trash")
def _trash():
    return trash.summary()


@app.post("/api/trash/purge")
def _purge(request: RestoreRequest):
    purged = trash.purge([library_path(f) for f in request.files])
    if not purged:
        raise HTTPException(status_code=404, detail="Nothing to delete")
    return {'files': purged}


# for a photo in the trash, by where it was in the library.  Not async, as with the library's
@app.get("/api/trash/thumb{path:path}")
def _trash_thumb(path: str, rotate: int = Depends(rotation_param), enhance: bool = False):
    return cached_image(
        lambda found, rotation, enhanced: thumbs.thumbnail(trash.trashed(found), rotation, enhanced, at=found),
        path, rotate, enhance
    )


@app.get("/api/trash/image{path:path}")
def _trash_image(path: str, rotate: int = Depends(rotation_param), enhance: bool = False):
    return cached_image(
        lambda found, rotation, enhanced: thumbs.display(trash.trashed(found), rotation, enhanced, at=found),
        path, rotate, enhance
    )


@app.delete("/api/trash")
def _empty_trash():
    trash.empty()
    return trash.summary()


# not async: decoding is slow, and would otherwise hold up every other request
@app.get("/api/image{path:path}")
def _image(path: str, rotate: int = Depends(rotation_param), enhance: bool = False):
    return cached_image(thumbs.display, path, rotate, enhance)


# not async, for the same reason.  A raw file behind a photo, developed, for the viewer's raw button
@app.get("/api/raw{path:path}")
def _raw(path: str, rotate: int = Depends(rotation_param), enhance: bool = False):
    return cached_image(thumbs.developed, path, rotate, enhance)


# not async, for the same reason.  A photo or raw file at full size, for zooming into in the viewer
@app.get("/api/full{path:path}")
def _full(path: str, rotate: int = Depends(rotation_param), enhance: bool = False):
    return cached_image(thumbs.zoomable, path, rotate, enhance)


@app.get("/api/original{path:path}")
def _original(path: str):
    path = library_path(path)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404)
    return FileResponse(path, filename=os.path.basename(path))


# not async: decoding is slow, and would otherwise hold up every other request
@app.get("/api/thumb{path:path}")
def _thumb(path: str, rotate: int = Depends(rotation_param), enhance: bool = False):
    return cached_image(thumbs.thumbnail, path, rotate, enhance)


@app.get("/api/tags")
async def _tags():
    return exif.tags()


@app.get("/api/exif")
async def _exif(source_file: str):
    exif.load_csv()
    exif._load_hidden_tags()
    rows = exif.db.execute(
        """
        SELECT * FROM exif
        WHERE SourceFile = ?
          AND photo_id NOT IN (SELECT photo_id FROM hidden_tag_photos)
        """,
        [source_file]
    ).fetchdf().astype(object).fillna('').to_dict(orient='records')
    if not rows:
        raise HTTPException(status_code=404)
    return rows[0]


@app.get("/api/dump")
async def _dump():
    exif.load_csv()
    exif._load_hidden_tags()
    hidden = exif.hidden_paths()

    def iterfile():
        if not hidden:
            with open(exif.EXIF_CSV, mode="rb") as fh:
                yield from fh
            return
        with open(exif.EXIF_CSV, mode="r", encoding="utf-8", errors="surrogateescape", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if header is None:
                return
            source_col = header.index('SourceFile') if 'SourceFile' in header else 0
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(header)
            yield buf.getvalue().encode('utf-8', errors='surrogateescape')
            for row in reader:
                if source_col < len(row) and row[source_col] in hidden:
                    continue
                buf.seek(0)
                buf.truncate(0)
                writer.writerow(row)
                yield buf.getvalue().encode('utf-8', errors='surrogateescape')

    return StreamingResponse(
        iterfile(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=exif-db.csv"}
    )


def day_of_year(text):
    # a day of the year written MM-DD, as a date in a leap year so that Feb 29 is one, or None
    if not re.fullmatch(r'\d{2}-\d{2}', text or ''):
        return None
    try:
        return datetime.date(2000, int(text[:2]), int(text[3:]))
    except ValueError:
        return None


def day_label(day):
    return f"{day:%B} {day.day}"


# photos taken on a day of the year in every year, today's unless another day is asked for.  Its
# own address, since the library's date is the month on screen
@app.get("/onthisday")
async def _onthisday(request: Request, day: str = None):
    today = datetime.date.today()
    shown = day_of_year(day) or day_of_year(f"{today:%m-%d}")
    # the year wraps around, with Feb 29 between Feb 28 and Mar 1
    previous = shown - datetime.timedelta(days=1) if (shown.month, shown.day) != (1, 1) else datetime.date(2000, 12, 31)
    following = shown + datetime.timedelta(days=1) if (shown.month, shown.day) != (12, 31) else datetime.date(2000, 1, 1)
    return timeline_page(
        request,
        f"On this day, {day_label(shown)}",
        {'day': f"{shown:%m-%d}"},
        empty_hint=f"No photos from {day_label(shown)} in any year.",
        back_url="/library/folders",
        back_label="Folders",
        folder='onthisday',
        day_steps={
            'label': day_label(shown),
            'previous': f"/onthisday?day={previous:%m-%d}",
            'previous_label': day_label(previous),
            'next': f"/onthisday?day={following:%m-%d}",
            'next_label': day_label(following),
            'today': (shown.month, shown.day) != (today.month, today.day)
        }
    )


class ReviewDecisions(BaseModel):
    approved: list[str] = []
    rejected: list[str] = []
    unreviewed: list[str] = []


class FavoriteChange(BaseModel):
    photo_id: str
    favorite: bool


class FavoritesChange(BaseModel):
    photo_ids: list[str]
    favorite: bool


class RotationChange(BaseModel):
    photo_id: str
    rotation: Rotation


class RotationsChange(BaseModel):
    rotations: dict[str, Rotation]


@app.post("/api/rotate")
async def _set_rotation(change: RotationChange):
    exif.set_rotations({change.photo_id: change.rotation})
    return "saved"


@app.post("/api/rotations")
async def _set_rotations(change: RotationsChange):
    exif.set_rotations(change.rotations)
    return "saved"


class EnhancedChange(BaseModel):
    photo_ids: list[str]
    enhanced: bool


# shown brighter and more colorful, which only changes the copies made for the screen, not the file
@app.post("/api/enhanced")
async def _set_enhanced(change: EnhancedChange):
    exif.set_enhanced(change.photo_ids, change.enhanced)
    return "saved"


@app.post("/api/favorite")
async def _set_favorite(change: FavoriteChange):
    exif.set_favorites([change.photo_id], change.favorite)
    return "saved"


@app.post("/api/favorites")
async def _set_favorites(change: FavoritesChange):
    exif.set_favorites(change.photo_ids, change.favorite)
    return "saved"


@app.get("/api/review")
async def _review_page(
    date: datetime.date = None,
    all_years: bool = True,
    status: ReviewStatus = 'unreviewed',
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=24, ge=1, le=200),
    recent_days: int = Query(default=0, ge=0, le=31)
):
    return exif.review_page(date_filter(date, all_years), status, offset, limit, recent_range(recent_days))


def kiosk_to_review(date):
    # the same photos the kiosk's link to the review queue goes through
    return exif.review_counts(date_filter(date, True), recent_range(KIOSK_RECENT_DAYS))[exif.UNREVIEWED]


@app.get("/api/review/today")
async def _review_today():
    date = datetime.date.today()
    return {
        'date': date.isoformat(),
        'unreviewed': kiosk_to_review(date),
        'photos': exif.photos_version(),
        'build': PAGE_BUILD
    }


@app.post("/api/review")
async def _record_reviews(decisions: ReviewDecisions):
    exif.record_reviews(decisions.approved, decisions.rejected, decisions.unreviewed)
    return "saved"


@app.delete("/api/review")
async def _reset_reviews(date: datetime.date = None, all_years: bool = True):
    return {'reset': exif.reset_reviews(date_filter(date, all_years))}


@app.get("/review")
async def _review(
    request: Request,
    date: datetime.date = None,
    all_years: bool = True,
    status: ReviewStatus = 'unreviewed',
    kiosk: str = None,
    recent_days: int = Query(default=0, ge=0, le=31)
):
    if date is None:
        scope = "All dates"
        done_url = "/library" if status == 'unreviewed' else "/manage"
    else:
        scope = f"{date:%B} {date.day}" + ("" if all_years else f", {date.year}")
        if recent_days:
            scope += f" and the past {recent_days} days"
        done_url = "/library?" + urlencode({'date': f"{date:%Y-%m}"})
    if kiosk is not None:
        done_url = f"/kiosk?{kiosk}" if kiosk else "/kiosk"
    return templates.TemplateResponse(
        request=request,
        name="review.html",
        context={
            "scope": scope,
            "status": status,
            "done_url": done_url,
            "kiosk": kiosk is not None,
            "query": {
                'status': status,
                'all_years': all_years,
                **({'date': date.isoformat()} if date else {}),
                **({'recent_days': recent_days} if recent_days else {})
            }
        }
    )


def screenshots_tile():
    photos = exif.screenshots()
    if not photos:
        return None
    return {'name': 'Screenshots', 'photos': len(photos), 'cover': photos[0], 'url': '/screenshots'}


def folder_tiles(binned):
    """
    The library's virtual folders, which gather photos from every month.  These show even when
    empty, so that it's clear where to look
    """
    def tile(name, url, photos, icon):
        return {'name': name, 'url': url, 'photos': len(photos), 'cover': photos[0] if photos else None, 'icon': icon}

    today = datetime.date.today()
    tiles = [
        tile('On this day', '/onthisday', exif.photos_on_day(f"{today:%m:%d}"), 'fa-calendar'),
        tile('Favorites', '/library/favorites', exif.favorites(), 'fa-heart'),
        tile('Hidden', '/library/hidden', exif.hidden_photos(), 'fa-eye-slash'),
        {**tile('Recycle bin', '/library/recycle-bin', binned, 'fa-trash-o'), 'trash': True}
    ]
    screenshots = screenshots_tile()
    cameras = exif.cameras()
    tiles.append({
        'name': 'Cameras',
        'url': '/library/cameras',
        'photos': len(cameras),
        'cover': cameras[0]['cover'] if cameras else None,
        'icon': 'fa-camera'
    })
    tagged = [
        {**tile(name, tag_url(name), exif.photos_with_ids(tags.photo_ids(name)), 'fa-tag'), 'tag': True}
        for name in tags.names()
    ]
    return tiles + ([screenshots] if screenshots else []) + tagged


def tag_url(name):
    return f"/library/tags/{quote(name, safe='')}"


def folder_date(path, dated_folders):
    """
    What a folder's name says about when its photos were taken, as a date and how to describe
    it, such as for "2002/2002.03.11 - Escalante", "2008.10 - Trip", "2024/04" or "2003 - Wedding".
    A bare year and month only counts if other photos there are really from that month: they can
    also be where a tool filed photos with nothing else to go on
    """
    if 'unsorted' in path.lower():
        return None
    parts = path.split('/')
    for position, part in reversed(list(enumerate(parts))):
        parent = parts[position - 1] if position else ''
        day = re.match(r'(\d{4})[.-](\d{2})[.-](\d{2})\b', part)
        month = re.match(r'(\d{4})[.-](\d{2})\b', part)
        filed_by_month = re.fullmatch(r'\d{2}', part) and re.fullmatch(r'\d{4}', parent)
        year = re.fullmatch(r'(\d{4})( - .*)?', part)
        try:
            if day:
                date = datetime.date(int(day[1]), int(day[2]), int(day[3]))
                label = f"{date:%B} {date.day}, {date.year}"
            elif month:
                date = datetime.date(int(month[1]), int(month[2]), 1)
                label = f"{date:%B %Y}"
            elif filed_by_month:
                if (path, f"{parent}:{part}") not in dated_folders:
                    return None
                date = datetime.date(int(parent), int(part), 1)
                label = f"{date:%B %Y}"
            elif year:
                date = datetime.date(int(year[1]), 1, 1)
                label = f"{date.year}, as January 1"
            else:
                continue
        except ValueError:
            continue
        if valid_photo_date(date):
            return {'date': date.isoformat(), 'label': label}
    return None


def valid_photo_date(date):
    return exif.LIBRARY_EARLIEST_YEAR <= date.year and date <= datetime.date.today()


def library_photo(photo):
    # with its date spelled out; a date's day can still be impossible, like Feb 30
    day = when = None
    try:
        taken = datetime.datetime.strptime(photo['taken'][:19], '%Y:%m:%d %H:%M:%S')
        # with its year, as the list has no headings for years or months
        day = f"{taken:%A}, {taken:%B} {taken.day}, {taken.year}"
        when = day
        # the time of a date given by hand doesn't mean anything
        if not photo['date_assigned']:
            when += f" · {taken.hour % 12 or 12}:{taken:%M %p}"
    except ValueError:
        pass
    return {**photo, 'day': day, 'when': when}


def undated_photo(photo, dated_folders):
    # undated photos are laid out by folder, which is the best clue to when they're from
    folder = os.path.dirname(photo['path'])
    return {
        **photo,
        'day': os.path.relpath(folder, exif.LIBRARY_ROOT),
        'when': None,
        'suggested': folder_date(folder, dated_folders)
    }


def undated_photos(photos):
    # by folder, newest first by what a folder's name suggests, and those with no date last
    dated_folders = exif.dated_folders()
    by_folder = sorted((undated_photo(photo, dated_folders) for photo in photos), key=lambda photo: photo['day'])
    return sorted(by_folder, key=lambda photo: (photo['suggested'] or {}).get('date', ''), reverse=True)


# ---- the timeline: every list of photos, newest first, a month at a time as it's scrolled to

# what a timeline can be narrowed to, as query parameters.  camera is there for a camera's photos,
# as "No camera" has no make or model to go by
TIMELINE_FILTERS = ('tag', 'person', 'place_kind', 'place_key', 'camera', 'make', 'model', 'folder', 'day', 'year', 'month', 'match')
UNDATED_KEY = 'undated'
# a year, or a month (YYYY-MM or undated), that any list of photos can be narrowed to
DATE_FILTERS = ('year', 'month')
# photos with any of the tags and people chosen, rather than all of them
MATCH_ANY = 'any'


# what can be more than one, each of which a photo has to have
LIST_FILTERS = ('tag', 'person')


def timeline_filters(query):
    filters = {key: query[key] for key in TIMELINE_FILTERS if key not in LIST_FILTERS and query.get(key)}
    for key in LIST_FILTERS:
        values = [value for value in query.getlist(key) if value]
        if values:
            filters[key] = values
    return filters


def as_list(value):
    # a page's own filter is one name, and the library's can be several
    return [] if not value else [value] if isinstance(value, str) else list(value)


def timeline_spec(filters):
    """
    What filters pick out of the library, as SQL for exif's timeline queries, its parameters, and
    whether it's hidden photos that are wanted
    """
    where, params, hidden = [], [], False
    by_id = "photo_id IN (SELECT UNNEST(?::VARCHAR[]))"
    if filters.get('person'):
        update_hidden_faces()
    chosen = [tags.photo_ids(name) for name in as_list(filters.get('tag'))]
    chosen += [people.person_photo_ids(name) for name in as_list(filters.get('person'))]
    if filters.get('match') == MATCH_ANY and len(chosen) > 1:
        where.append(' OR '.join(f'({by_id})' for _ in chosen))
        params += chosen
    else:
        for ids in chosen:
            where.append(by_id)
            params.append(ids)
    month, year = filters.get('month'), filters.get('year')
    if month == UNDATED_KEY:
        where.append(f"({exif.LIBRARY_MONTH}) IS NULL")
    elif month and re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', month):
        where.append(f"({exif.LIBRARY_MONTH}) = ?")
        params.append(month.replace('-', ':'))
    elif year and re.fullmatch(r'\d{4}', year):
        where.append(f"LEFT(({exif.LIBRARY_MONTH}), 4) = ?")
        params.append(year)
    if filters.get('place_kind') and filters.get('place_key'):
        where.append("SourceFile IN (SELECT UNNEST(?::VARCHAR[]))")
        params.append(list(places.paths_at(filters['place_kind'], filters['place_key'])))
    if filters.get('camera'):
        where.append(f"{exif.CAMERA_MAKE} IS NOT DISTINCT FROM ? AND {exif.CAMERA_MODEL} IS NOT DISTINCT FROM ?")
        params += [filters.get('make') or None, filters.get('model') or None]
    if filters.get('day'):
        day = day_of_year(filters['day'])
        where.append(exif.ON_DAY_FILTER if day else 'false')
        params.append(f"{day:%m:%d}" if day else None)
    folder = filters.get('folder')
    if folder == 'favorites':
        where.append('favorite')
    elif folder == 'hidden':
        clause, values = exif.hidden_filter()
        where.append(clause)
        params += values
        hidden = True
    elif folder == 'screenshots':
        where.append(exif.screenshot_filter() or 'false')
    return ' AND '.join(f'({clause})' for clause in where) or 'true', params, hidden


def timeline_month_key(taken):
    # which month of a timeline a photo with this date is in
    dated = re.match(r'(\d{4}):(0[1-9]|1[0-2]):', taken or '')
    return f"{dated[1]}-{dated[2]}" if dated and int(dated[1]) >= exif.LIBRARY_EARLIEST_YEAR else UNDATED_KEY


def timeline_months(filters):
    """
    The months a timeline has, newest first and undated last, as the page lays them out before
    any of their photos have loaded
    """
    months = []
    for entry in exif.timeline_months(*timeline_spec(filters)):
        month = entry['month']
        if month:
            first = datetime.date(int(month[:4]), int(month[5:7]), 1)
            months.append({'key': f"{month[:4]}-{month[5:7]}", 'label': f"{first:%B %Y}", 'year': month[:4], 'count': entry['photos'], 'days': entry['days']})
        else:
            months.append({'key': UNDATED_KEY, 'label': 'Undated', 'year': None, 'count': entry['photos'], 'days': entry['days']})
    return months


def timeline_month_photos(key, filters):
    if key != UNDATED_KEY and not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', key):
        raise HTTPException(status_code=422, detail="A month is YYYY-MM, or undated")
    month = None if key == UNDATED_KEY else key.replace('-', ':')
    photos = exif.timeline_photos(month, *timeline_spec(filters))
    return undated_photos(photos) if month is None else list(map(library_photo, photos))


def date_filters(query):
    # a month, which says its year too, or else a year, as the address asks for them
    month, year = query.get('month'), query.get('year')
    if month == UNDATED_KEY or (month and re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', month)):
        return {'month': month}
    if year and re.fullmatch(r'\d{4}', year):
        return {'year': year}
    return {}


def timeline_page(request, title, filters, empty_hint=None, **context):
    """
    A list of photos from anywhere in the library, newest first, filled in a month at a time as it's
    scrolled to.  filters are what it's narrowed to, which the page also asks for each month by.
    Any list can also be narrowed to a year or month, but On this day, where the year box goes to a
    year of that day
    """
    dates = {} if context.get('day_steps') else date_filters(request.query_params)
    filters = {**filters, **dates}
    months = timeline_months(filters)
    # every year and month the list has without its date, for choosing another
    undated_filters = {key: value for key, value in filters.items() if key not in DATE_FILTERS}
    date_months = timeline_months(undated_filters) if dates else months
    if dates and not months:
        empty_hint = "Nothing from then matches."
    update_hidden_faces()
    return templates.TemplateResponse(
        request=request,
        name="library_month.html",
        context={
            "title": title,
            "months": months,
            "filters": filters,
            "today": datetime.date.today().isoformat(),
            "earliest": f"{exif.LIBRARY_EARLIEST_YEAR}-01-01",
            "known_names": people.known_names(),
            "date_months": date_months,
            # what the year and month boxes say, or None where they only go to a date
            "date_filter": None if context.get('day_steps') else dates,
            **({"hint": empty_hint} if not months and empty_hint else {}),
            **context
        }
    )


@app.get("/api/timeline")
async def _timeline_month(request: Request, month: str):
    return timeline_month_photos(month, timeline_filters(request.query_params))


# after a change of date, which can move photos into a month the page didn't have
@app.get("/api/timeline/months")
async def _timeline_months(request: Request):
    return timeline_months(timeline_filters(request.query_params))


@app.get("/library")
async def _library(
    request: Request,
    tag: list[str] = Query(default=[]),
    person: list[str] = Query(default=[]),
    place_kind: str = None,
    place_key: str = None,
    match: str = None
):
    place = places.describe(place_kind, place_key) if place_kind and place_key else None
    tag, person = [name for name in tag if name], [name for name in person if name]
    # any or all only means something with two or more
    match = MATCH_ANY if match == MATCH_ANY and len(tag) + len(person) > 1 else None
    filters = {
        key: value
        for key, value in (('tag', tag), ('person', person), ('place_kind', place and place_kind), ('place_key', place and place_key), ('match', match))
        if value
    }
    return timeline_page(
        request,
        "Photos",
        filters,
        empty_hint="Nothing matches these filters." if filters else "No photos yet.",
        filtering=True,
        place=place,
        tag_names_shown=tags.names(),
        person=None,
        filter_people=person,
        filter_tags=tag,
        filter_match=match
    )


# what Messages, Slack and other apps say when they fetch a link to build its preview.  They don't
# run scripts, but are sent the page without one anyway, in case one would
LINK_PREVIEWERS = ('facebookexternalhit', 'Facebot', 'Twitterbot', 'Slackbot', 'WhatsApp', 'Discordbot', 'TelegramBot')


def public_base(request):
    """
    The address the app is reached at, for links inside a preview, which have to be whole.  Behind
    the NAS's reverse proxy the app itself is reached by plain http, though nobody else reaches it so
    """
    host = request.headers.get('x-forwarded-host') or request.headers.get('host') or request.url.netloc
    scheme = request.headers.get('x-forwarded-proto') or ('https' if '.ts.net' in host else request.url.scheme)
    return f"{scheme}://{host}"


def share_page(request, target, title, description=None, image=None, video=None, size=None):
    """
    A page to link to that carries a preview: its title, a picture and, for a movie, the movie.  A
    person who opens it goes straight on to target in the app
    """
    base = public_base(request)
    agent = request.headers.get('user-agent', '')
    return templates.TemplateResponse(
        request=request,
        name="share.html",
        context={
            "title": title,
            "description": description,
            "url": f"{base}{request.url.path}?{request.url.query}",
            "image": image and f"{base}{image}",
            "video": video and f"{base}{video}",
            "video_width": size[0] if size else None,
            "video_height": size[1] if size else None,
            "target": target,
            "previewing": any(name in agent for name in LINK_PREVIEWERS)
        }
    )


def place_words(path):
    location = places.location_of(path)
    if not location:
        return None
    return location['label'] or ', '.join(part for part in (location['city'], location['state'], location['country']) if part)


# a link to one photo that stays right if its date changes: it goes to wherever the photo is now,
# and opens it there.  The page it gives first carries a preview of the photo
@app.get("/photo")
async def _photo_link(request: Request, id: str):
    found = exif.duplicate_photos([id])
    if not found:
        return RedirectResponse(url="/library")
    photo = found[0]
    place = "/library/hidden" if photo['status'] == exif.REJECTED else "/library"
    target = f"{place}?{urlencode({'date': timeline_month_key(photo['date']), 'open': id})}"
    when = library_photo({'taken': photo['date'], 'date_assigned': True})['day'] if photo['dated'] else None
    return share_page(
        request,
        target,
        f"Photo from {when}" if when else photo['name'],
        place_words(photo['path']),
        image=f"/api/image{quote(photo['path'])}{look_query(photo)}"
    )


# the same for a movie, which opens the player on it
@app.get("/movie")
async def _movie_link(request: Request, path: str):
    clip = next((clip for clip in movies.clips() if clip['path'] == path), None)
    if clip is None:
        return RedirectResponse(url="/movies")
    taken = clip['taken'] and datetime.datetime.strptime(clip['taken'][:19], '%Y-%m-%d %H:%M:%S')
    when = None if not taken else f"{taken:%B %Y}" if clip['precision'] == 'month' else f"{taken:%A}, {taken:%B} {taken.day}, {taken.year}"
    minutes, seconds = divmod(round(clip['duration']), 60)
    description = ' · '.join(part for part in (when if clip['title'] else None, place_words(path), f"{minutes}:{seconds:02d}") if part)
    poster = None
    try:
        thumbs.video_poster(library_path(path), 'XL', clip['rotation'])
        poster = f"/api/poster{quote(path)}?size=XL" + (f"&rotate={clip['rotation']}" if clip['rotation'] else '')
    except Exception:
        pass
    return share_page(
        request,
        f"/movies?{urlencode({'path': path})}",
        clip['title'] or (f"Video from {when}" if when else path.split('/')[-1]),
        description,
        image=poster,
        # the copy every phone can play, where there's a choice
        video=f"/api/movie{quote(path)}?hevc=false"
    )


@app.get("/library/folders")
async def _folders(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="library.html",
        context={"folders": folder_tiles(await trash_photos())}
    )


# where the month pages used to be, for anything that still links to one
@app.get("/library/undated")
async def _library_undated():
    return RedirectResponse(url=f"/library?date={UNDATED_KEY}")


@app.get("/library/{year:int}/{month:int}")
async def _library_month(year: int, month: int):
    return RedirectResponse(url=f"/library?date={year:04d}-{month:02d}" if 1 <= month <= 12 else "/library")


@app.get("/library/favorites")
async def _favorites(request: Request):
    return timeline_page(
        request,
        "Favorites",
        {'folder': 'favorites'},
        empty_hint="No favorites yet. The heart on a photo adds it here.",
        back_url="/library/folders",
        back_label="Folders",
        folder='favorites'
    )


@app.get("/library/tags/{name}")
async def _tag(request: Request, name: str):
    if not tags.exists(name):
        return RedirectResponse(url='/library/folders')
    return timeline_page(
        request,
        name,
        {'tag': name},
        empty_hint=(
            "No photos have this tag yet. To add some, open a photo and press the tag button, or "
            "select photos and use Tag."
        ),
        back_url="/library/folders",
        back_label="Folders",
        folder='tag',
        tag=name
    )


def camera_name(make, model):
    """
    What to call a camera: its model if that already says who made it, as "NIKON D90" does for
    "NIKON CORPORATION", or else both, as in "Apple iPhone 15 Pro"
    """
    if not make and not model:
        return 'No camera'
    if not make or not model:
        return make or model
    folded = model.casefold()
    if any(len(word) > 2 and word in folded for word in make.casefold().split()):
        return model
    return f"{make} {model}"


@app.get("/library/cameras")
async def _cameras(request: Request):
    cameras = [
        {
            **camera,
            'name': camera_name(camera['make'], camera['model']),
            'url': info.camera_url(camera['make'], camera['model']),
            'years': (
                None if not camera['first'] else
                camera['first'] if camera['first'] == camera['last'] else f"{camera['first']} to {camera['last']}"
            )
        }
        for camera in exif.cameras()
    ]
    return templates.TemplateResponse(request=request, name="cameras.html", context={"cameras": cameras})


@app.get("/library/camera")
async def _camera(request: Request, make: str = None, model: str = None):
    filters = {'camera': '1', **({'make': make} if make else {}), **({'model': model} if model else {})}
    if not timeline_months(filters):
        return RedirectResponse(url='/library/cameras')
    return timeline_page(
        request,
        camera_name(make, model),
        filters,
        back_url="/library/cameras",
        back_label="Cameras",
        hint="Photos with no camera in their details, such as screenshots, scans and saved pictures." if not make and not model else None
    )


@app.get("/library/hidden")
async def _hidden(request: Request):
    return timeline_page(
        request,
        "Hidden",
        {'folder': 'hidden'},
        empty_hint="Nothing is hidden. Copies hidden as duplicates are on the Duplicates page.",
        back_url="/library/folders",
        back_label="Folders",
        folder='hidden',
        hint=(
            "Photos hidden from the library or left unchecked in the review queue. Unhiding one "
            "puts it back in the library, unreviewed. Copies hidden as duplicates are on the "
            "Duplicates page."
        )
    )


async def trash_photos():
    """
    What's in the trash from the library, newest deletion first.  When each was deleted comes from
    the log of deletions if it's there, as the trash's own times change if it's copied
    """
    # going through the trash is slow on a NAS, unlike the index, which is only used from here
    photos = await run_in_threadpool(trash.library_photos)
    looks = exif.looks_by_path(photo['path'] for photo in photos)
    logged = exif.deletion_times()
    photos = [
        {
            **photo,
            'rotation': looks.get(photo['path'], (0, False))[0],
            'enhanced': looks.get(photo['path'], (0, False))[1],
            'deleted': max((logged[f] for f in photo['files'] if f in logged), default=photo['deleted'])
        }
        for photo in photos
    ]
    return sorted(photos, key=lambda photo: (-photo['deleted'], photo['path']))


def trash_photo(photo):
    deleted = datetime.datetime.fromtimestamp(photo['deleted'])
    day = f"{deleted:%A}, {deleted:%B} {deleted.day}, {deleted.year}"
    return {
        # unique, and nothing else here goes by a photo's id
        'id': photo['path'],
        'path': photo['path'],
        'files': photo['files'],
        'rotation': photo['rotation'],
        'enhanced': photo['enhanced'],
        'status': None,
        'favorite': False,
        'date_assigned': False,
        'day': f"Deleted {day}",
        'when': f"Deleted {day} · {deleted.hour % 12 or 12}:{deleted:%M %p}"
    }


@app.get("/library/recycle-bin")
async def _recycle_bin(request: Request):
    photos = [trash_photo(photo) for photo in await trash_photos()]
    return templates.TemplateResponse(
        request=request,
        name="library_month.html",
        context={
            "title": "Recycle bin",
            # one list, laid out by the day each was deleted, with nothing to load
            "months": [{'key': 'bin', 'label': None, 'year': None, 'count': len(photos), 'days': 0}] if photos else [],
            "photos": photos,
            "filters": {},
            "back_url": "/library/folders",
            "back_label": "Folders",
            "folder": 'trash',
            "hint": (
                "Deleted photos stay here until they're deleted again from here or the trash is "
                "emptied from Manage. Deleting from here can't be undone."
            ) if photos else "Nothing has been deleted."
        }
    )


@app.get("/screenshots")
async def _screenshots(request: Request):
    return timeline_page(
        request,
        "Screenshots",
        {'folder': 'screenshots'},
        empty_hint=(
            "Screenshots show up here after the next scan, which reads every photo again to find them."
            if exif.screenshot_filter() is None else "No screenshots."
        ),
        back_url="/library/folders",
        back_label="Folders",
        # or another copy, such as one in a different backup folder, would take its place
        delete_every_copy=True
    )


def check_photos_after_scan():
    """
    Once a scan has succeeded, check for faces in anything that hasn't been checked, which is
    what it added along with anything an earlier check didn't get to.  This waits for its turn,
    since a check already running was given its photos before the scan found the new ones
    """
    result = scans.last_result()
    if not result or result.get('exit_code') != 0 or result['finished'] <= faces.last_scan_checked():
        return
    if scans.running() or faces.job.running():
        return
    photos = exif.photos_to_check_for_faces()
    # with multiple workers, the worker's own lock lets only one of these run
    if photos:
        faces.job.start(photos, exif.FACES_CSV)
    faces.set_last_scan_checked(result['finished'])


# on the event loop rather than a thread of its own, like everything else using the database
async def check_photos_after_scans():
    while True:
        await asyncio.sleep(SCAN_RESULT_POLL_SECS)
        try:
            update_hidden_faces()
        except Exception as e:
            logger.warning(f"Can't update hidden faces: {e}")
        try:
            check_photos_after_scan()
        except Exception as e:
            logger.warning(f"Can't start checking new photos for faces: {e}")
        try:
            duplicates.check()
        except Exception as e:
            logger.warning(f"Can't check for duplicates: {e}")
        started = False
        try:
            started = find_new_people()
        except Exception as e:
            logger.warning(f"Can't start finding people: {e}")
        try:
            # not straight after people, whose worker may not have its lock yet
            if not started:
                started = find_new_dogs()
        except Exception as e:
            logger.warning(f"Can't start finding dogs: {e}")
        try:
            if not started:
                started = find_people_in_new_videos()
        except Exception as e:
            logger.warning(f"Can't start finding people in videos: {e}")
        try:
            if not started:
                await warm_up_people()
        except Exception as e:
            logger.warning(f"Can't get the people page ready: {e}")
        try:
            if not started:
                await name_people_in_videos()
        except Exception as e:
            logger.warning(f"Can't name the people in videos: {e}")


_people_checked = {}
_people_warmed = {}


def jobs_running():
    # the jobs that each want all the processor they can get, so that only one runs at a time
    return scans.running() or faces.job.running() or people.job.running() or people.dogs_job.running() or people.video_job.running()


def _finished(progress):
    return progress.get('finished') if progress else None


async def warm_up_people():
    """
    Works out who groups look like and the map of them once a scan and the jobs after it are done,
    and once after starting, so that /people doesn't wait a minute or two for them.  They're worked
    out again as names change, but only when someone looks
    """
    busy = jobs_running()
    if busy or not people.available():
        return
    key = (
        _finished(scans.last_result()),
        _finished(people.job.progress()),
        _finished(people.dogs_job.progress()),
        _finished(people.video_job.progress())
    )
    if _people_warmed.get('key') == key:
        return

    def work():
        update_hidden_faces()
        return people.warm_up()
    # the summary takes a few seconds, which would hold up every page if it ran here
    if await asyncio.to_thread(work):
        _people_warmed['key'] = key


def find_new_people():
    """
    Finds the faces in photos the check for faces has just found some in, and says whether it started.
    Once the library has been gone through, that is: the first time takes days here, so it's only
    started on request
    """
    busy = jobs_running()
    if busy or not people.has_scanned():
        return False
    stamp = exif.faces_stamp()
    if _people_checked.get('stamp') != stamp:
        _people_checked['stamp'] = stamp
        photos = people.to_scan(exif.photos_with_faces())
        if photos:
            return people.start(photos)
    return False


_dogs_checked = {}


def find_new_dogs():
    """
    Finds the dogs in photos that haven't been looked at for them, after the faces in them have been
    found, as both want the processor, and says whether it started.  Like finding people, only once
    the library has been gone through, which was done for this one on a faster computer
    """
    busy = jobs_running()
    if busy or not people.has_looked_for_dogs():
        return False
    stamp, _ = exif.shown_photos()
    if _dogs_checked.get('stamp') != stamp:
        _dogs_checked['stamp'] = stamp
        photos = people.to_look_for_dogs(exif.shown_photo_list())
        if photos:
            return people.look_for_dogs(photos)
    return False


_videos_checked = {}


def find_people_in_new_videos():
    """
    Finds the people in videos that haven't been looked at yet, after the jobs on photos, as they all
    want the processor, and says whether it started.  Like finding people, only once every video has been gone through, which was
    done for this library on a faster computer
    """
    if jobs_running() or not people.has_looked_in_videos():
        return False
    clips = movies.clips()
    # so that a video that can't be read is tried again only once the videos have changed
    stamp = [clip['id'] for clip in clips]
    if _videos_checked.get('stamp') != stamp:
        _videos_checked['stamp'] = stamp
        videos = people.videos_to_look_in(clips)
        if videos:
            return people.look_in_videos(videos)
    return False


async def name_people_in_videos():
    """
    Works out who's in videos again once names in photos have changed, while nothing else is running
    """
    if jobs_running() or not people.available() or not people.has_looked_in_videos():
        return
    update_hidden_faces()
    await asyncio.to_thread(people.name_videos_again)


def update_hidden_faces():
    stamp, shown = exif.shown_photos()
    people.set_hidden_photos(stamp, shown)


class FaceNames(BaseModel):
    face_ids: list[str]
    # blank for faces that aren't anyone worth naming
    name: str = Field(max_length=80)
    # moved because they seemed to be someone else, so not to be asked about again
    checked: bool = False


class FaceNamesRestore(BaseModel):
    previous: dict[str, str | None]
    checked: bool = False


class FaceIds(BaseModel):
    face_ids: list[str]


class FacesChecked(BaseModel):
    face_ids: list[str]
    checked: bool


class FacesNotPerson(BaseModel):
    face_ids: list[str]
    name: str
    not_person: bool


class PersonRename(BaseModel):
    name: str
    new_name: str = Field(max_length=80)


class PersonName(BaseModel):
    name: str


class PersonCover(BaseModel):
    name: str
    # or null to go back to choosing one automatically
    face_id: str | None


@app.get("/people")
async def _people(request: Request, tab: Literal['suggested', 'groups', 'map'] = None, sort: Literal['biggest', 'tightest'] = 'biggest'):
    update_hidden_faces()
    tab = tab or 'map'
    view = {'suggested': people.SUGGESTED, 'groups': sort, 'map': people.MAP}[tab]
    overview = people.overview(view)
    return templates.TemplateResponse(
        request=request,
        name="people.html",
        context={
            **overview,
            "tab": tab,
            "sort": sort,
            "tight_days": people.TIGHT_DAYS,
            "next_groups": more_groups_url(view, overview['groups']) if overview['more_groups'] else None,
            "known_names": people.known_names(),
            "status": people.job.status()
        }
    )


def faces_by_year(faces, photos=None):
    # which year each (face, photo)'s photo is from, going by the same dates as the person's photos
    taken = {photo['id']: photo_year(photo) for photo in (photos_of_faces(faces) if photos is None else photos)}
    by_year = {}
    for face, photo in faces:
        if photo in taken:
            by_year.setdefault(taken[photo], []).append(face)
    return by_year


def photos_of_faces(faces):
    return exif.photos_with_ids(list({photo for _, photo in faces}))


def faces_newest_first(faces, photos):
    """
    (face, photo)s by when their photo was taken, newest day first and oldest first within a day,
    with undated photos and any not in the library last.  Faces from the same moment keep the
    order they came in.
    """
    taken = {photo['id']: photo['taken'] for photo in photos if photo_year(photo) != UNDATED_YEAR}
    dated = sorted((pair for pair in faces if pair[1] in taken), key=lambda pair: taken[pair[1]])
    dated.sort(key=lambda pair: taken[pair[1]][:10], reverse=True)
    return dated + [pair for pair in faces if pair[1] not in taken]


def years_newest_first(by_year):
    years = sorted((key for key in by_year if key != UNDATED_YEAR), reverse=True)
    return years + [UNDATED_YEAR] if UNDATED_YEAR in by_year else years


def people_faces_page(request, title, faces, url, year=None, photos_url=None, name=None, group=None, page=1, comparing=None, show_map=False):
    photos = photos_of_faces(faces)
    # a person's faces go by date, while a group's stay best first, to help say who they are
    if name:
        faces = faces_newest_first(faces, photos)
    by_year = faces_by_year(faces, photos)
    # a year whose faces have all gone by now leaves all of them
    shown_year = year if year in by_year and not comparing else None
    face_ids = by_year[shown_year] if shown_year else [face for face, _ in faces]
    year_query = {'year': shown_year} if shown_year else {}
    comparison = None
    if comparing == people.DOUBTS:
        comparison = people.doubtful_faces(name)
    elif comparing == people.LIKE and not show_map:
        comparison = people.faces_like(name)
    rows = {}
    if comparison:
        rows = {face['id']: face['row'] for face in comparison['faces']}
        face_ids = list(rows)
    # the map fetches what it shows itself
    details = [] if show_map else people.face_details(face_ids[(page - 1) * people.PAGE_FACES:page * people.PAGE_FACES])
    sections = {}
    for face in details if comparison else []:
        if comparing == people.LIKE:
            face['called'] = rows[face['id']]
        sections.setdefault(rows[face['id']], []).append(face)
    rail = [
        {'label': 'All', 'faces': len(faces), 'url': url, 'current': not shown_year and not comparing},
        *([
            {'label': 'May be someone else', 'faces': None, 'url': f"{url}?check=1", 'current': comparing == people.DOUBTS},
            {'label': f"Looks like {name}", 'faces': None, 'url': f"{url}?similar=1", 'current': comparing == people.LIKE}
        ] if name else []),
        *(
            {'label': key, 'faces': len(by_year[key]), 'url': f"{url}?{urlencode({'year': key})}", 'current': key == shown_year}
            for key in years_newest_first(by_year)
        )
    ]
    working = bool(comparison and comparison['working'])
    return templates.TemplateResponse(
        request=request,
        name="people_faces.html",
        context={
            "title": title,
            "faces": details,
            "sections": [
                {
                    'heading': f"Look like {key}" if comparing == people.DOUBTS else f"Called {key}" if key else "Not named yet",
                    # what each of the row's two buttons says they are: stays is '' for no name
                    'move_to': key if comparing == people.DOUBTS else name,
                    'stays': name if comparing == people.DOUBTS else key or '',
                    'faces': value
                }
                for key, value in sections.items()
            ],
            "comparing": comparing,
            "show_map": show_map,
            "similar_url": f"{url}?similar=1",
            "working": working,
            "failed": bool(comparison and comparison['failed']),
            "total": len(faces) if working else len(face_ids),
            "photos_url": f"{photos_url}?{urlencode(year_query)}" if photos_url and shown_year else photos_url,
            "name": name,
            "group": group,
            "years_rail": rail if name or len(by_year) > 1 else [],
            "shown_year": shown_year,
            # a group's are only ever the best ones, with the rest coming up as those get named
            "next_url": f"{url}?{urlencode({**year_query, 'page': page + 1})}" if name and not comparing and page * people.PAGE_FACES < len(face_ids) else None,
            "cover": people.chosen_cover(name) if name else None,
            "known_names": people.known_names()
        }
    )


def more_groups_url(view, groups):
    # where to carry on from the last of these
    last = groups[-1]
    return f"/api/people/groups?{urlencode({'view': view, 'score': last['score'], 'faces': last['faces'], 'after': last['id']})}"


@app.get("/api/people/groups")
async def _more_groups(request: Request, view: Literal['suggested', 'biggest', 'tightest'], score: float, faces: int, after: int):
    update_hidden_faces()
    groups, more = people.groups_after(view, score, faces, after)
    return templates.TemplateResponse(
        request=request,
        name="_person_groups.html",
        context={"groups": groups, "next_groups": more_groups_url(view, groups) if more else None}
    )


@app.get("/api/people/map")
async def _people_map(request: Request, near: str = None):
    update_hidden_faces()
    found = json.dumps(people.cluster_map(near), separators=(',', ':')).encode()
    # about 430KB of numbers for a thousand dots, which squeeze to about a quarter
    if 'gzip' not in request.headers.get('accept-encoding', ''):
        return Response(found, media_type='application/json')
    return Response(gzip.compress(found, 6), media_type='application/json', headers={'Content-Encoding': 'gzip', 'Vary': 'Accept-Encoding'})


class PersonFamily(BaseModel):
    name: str
    family: bool


@app.post("/api/people/family")
async def _set_family(choice: PersonFamily):
    people.set_family(choice.name, choice.family)
    return "saved"


class PersonParent(BaseModel):
    name: str
    slot: Literal['mom', 'dad']
    # or null or blank for nobody
    parent: str | None


@app.post("/api/people/parent")
async def _set_parent(choice: PersonParent):
    parent = clean_name(choice.parent or '') or None
    if parent == choice.name:
        raise HTTPException(status_code=422, detail="Someone can't be their own parent")
    if parent is not None and parent not in people.known_names():
        raise HTTPException(status_code=404, detail=f"There's nobody called {parent}")
    previous = people.set_parent(choice.name, choice.slot, parent)
    return {'previous': previous, 'family': {'parents': people.parents_of(choice.name), **people.relatives(choice.name)}}


@app.get("/people/group/{group_id}")
async def _people_group(request: Request, group_id: int, year: str = None):
    update_hidden_faces()
    faces = people.group_faces(group_id)
    # groups change as faces in them are named
    if not faces:
        return RedirectResponse(url='/people')
    return people_faces_page(request, "Who is this?", faces, f"/people/group/{group_id}", year, group=group_id)


@app.get("/people/group/{group_id}/ids")
async def _people_group_ids(group_id: int, year: str = None):
    update_hidden_faces()
    faces = people.group_faces(group_id)
    # a year that has emptied must not turn into the whole group, as these are about to be named
    face_ids = faces_by_year(faces).get(year) if year else [face for face, _ in faces]
    if not face_ids:
        raise HTTPException(status_code=404, detail="That group has changed")
    return face_ids


@app.get("/people/{name}/faces")
async def _person_faces(request: Request, name: str, year: str = None, page: int = 1, check: bool = False, similar: bool = False, map: bool = False):
    update_hidden_faces()
    faces = people.person_faces(name)
    if not faces:
        return RedirectResponse(url='/people')
    return people_faces_page(
        request,
        name,
        faces,
        f"/people/{quote(name)}/faces",
        year,
        photos_url=f"/people/{quote(name)}",
        name=name,
        page=max(page, 1),
        comparing=people.DOUBTS if check else people.LIKE if similar else None,
        show_map=similar and map
    )


@app.get("/people/{name}")
async def _person(request: Request, name: str):
    if not timeline_months({'person': name}):
        return RedirectResponse(url='/people')
    return timeline_page(
        request,
        name,
        {'person': name},
        back_url="/people",
        back_label="People",
        faces_url=f"/people/{quote(name)}/faces",
        videos_url=f"/movies?{urlencode({'person': name})}" if people.has_videos(name) else None,
        person=name
    )


# ---- exports: photos of chosen people copied into a folder of their own, with a site for sharing


class ExportPassword(BaseModel):
    # one password shared by everyone the export is for, or '' for none
    password: str = Field(default='', max_length=200)


class ExportRequest(ExportPassword):
    title: str = Field(min_length=1, max_length=80)
    files: Literal['original', 'jpeg'] = 'jpeg'
    # a zip of the export's photos, for its site to offer
    zip: bool = True
    # the photos selected in the library, or else a whole list of them, by its filters
    photo_ids: list[str] = []
    filters: dict[str, str | list[str]] | None = None
    # people selected in the library filter when exporting individual photos
    selected_people: list[str] = []
    # to go on R2 as soon as it's made
    publish: bool = False


def export_filters(filters):
    """
    A list's filters as the page has them, keeping only what a list can be narrowed to.  Hidden
    photos are never exported, so not the Hidden folder
    """
    if filters.get('folder') not in (None, 'favorites', 'screenshots'):
        raise HTTPException(status_code=422, detail="Hidden photos and the recycle bin can't be exported")
    kept = {}
    for key, value in filters.items():
        if key not in TIMELINE_FILTERS:
            continue
        kept[key] = [str(each) for each in as_list(value)] if key in LIST_FILTERS else str(value)
    return kept


def list_photos(filters):
    where, params, _ = timeline_spec(filters)
    return exif.filtered_photos(where, params)


exports.list_photos = list_photos


def describe_list(filters):
    # a list as words, for the Exports page: "Photos with Jane or Lucy, from 2019, at Home"
    words = [{'favorites': 'Favorites', 'screenshots': 'Screenshots'}.get(filters.get('folder'), 'Photos')]
    chosen = as_list(filters.get('person')) + as_list(filters.get('tag'))
    if chosen:
        words.append('with ' + (' or ' if filters.get('match') == MATCH_ANY else ' and ').join(chosen))
    if filters.get('camera'):
        words.append('from ' + camera_name(filters.get('make'), filters.get('model')))
    if filters.get('place_kind') and filters.get('place_key'):
        place = places.describe(filters['place_kind'], filters['place_key'])
        if place:
            words.append('at ' + place['label'])
    month, year = filters.get('month'), filters.get('year')
    if month == UNDATED_KEY:
        words.append('with no date')
    elif month and re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', month):
        words.append(f"from {datetime.date(int(month[:4]), int(month[5:]), 1):%B %Y}")
    elif year:
        words.append(f"from {year}")
    if filters.get('day') and day_of_year(filters['day']):
        words.append(f"taken on {day_label(day_of_year(filters['day']))}")
    return ', '.join([' '.join(words[:2])] + words[2:]) if len(words) > 1 else words[0]


@app.get("/exports")
def _exports(request: Request):
    return templates.TemplateResponse(request=request, name="exports.html")


@app.get("/api/exports")
def _list_exports():
    return {'exports': exports.listing(), 'running': exports.job.running(), 'can_publish': exports.can_publish()}


@app.post("/api/exports")
def _create_export(request: ExportRequest):
    if exports.job.running():
        raise HTTPException(status_code=409, detail="Another export is being made. Try again when it's finished.")
    filters = export_filters(request.filters) if request.filters is not None else None
    if not request.photo_ids and filters is None:
        raise HTTPException(status_code=422, detail="Select some photos to export")
    if request.publish and not exports.can_publish():
        raise HTTPException(status_code=409, detail="Set CLOUDFLARE_API_TOKEN to publish exports")
    title = ' '.join(request.title.split())
    if not title:
        raise HTTPException(status_code=422, detail="Give the export a name")
    selected_people = [name for name in request.selected_people if name] if filters is None else []
    made = exports.create(
        title, request.photo_ids, request.files, request.password.strip(), request.zip, request.publish,
        filters=filters, description=filters is not None and describe_list(filters),
        selected_people=selected_people
    )
    if made is None:
        raise HTTPException(status_code=409, detail="Another export is being made. Try again when it's finished.")
    return {'slug': made['slug'], 'total': made['total']}


# again, to add photos new to the library and take away those that have gone from it
@app.post("/api/exports/{slug}/update")
def _update_export(slug: str):
    if not exports.get(slug):
        raise HTTPException(status_code=404)
    if exports.start(slug) is None:
        raise HTTPException(status_code=409, detail="Another export is being made. Try again when it's finished.")
    return "started"


# moves the photos to where the new password says, so it waits for any export being made
@app.post("/api/exports/{slug}/password")
def _set_export_password(slug: str, change: ExportPassword):
    if not exports.get(slug):
        raise HTTPException(status_code=404)
    if exports.set_password(slug, change.password.strip()) is None:
        raise HTTPException(status_code=409, detail="Another export is being made. Try again when it's finished.")
    return "started"


# on Cloudflare R2, from its r2.dev address, and again after each update
@app.post("/api/exports/{slug}/publish")
def _publish_export(slug: str):
    if not exports.get(slug):
        raise HTTPException(status_code=404)
    if not exports.can_publish():
        raise HTTPException(status_code=409, detail="Set CLOUDFLARE_API_TOKEN to publish exports")
    if exports.publish(slug) is None:
        raise HTTPException(status_code=409, detail="Another export is being made. Try again when it's finished.")
    return "started"


@app.post("/api/exports/{slug}/unpublish")
def _unpublish_export(slug: str):
    if not exports.get(slug):
        raise HTTPException(status_code=404)
    if exports.unpublish(slug) is None:
        raise HTTPException(status_code=409, detail="Another export is being made. Try again when it's finished.")
    return "started"


@app.delete("/api/exports/running")
def _stop_export():
    if not exports.stop():
        raise HTTPException(status_code=409, detail="No export is being made")
    return "stopping"


@app.delete("/api/exports/{slug}")
def _delete_export(slug: str):
    spec = exports.get(slug)
    if not spec:
        raise HTTPException(status_code=404)
    if spec.get('published'):
        raise HTTPException(status_code=409, detail="Unpublish this export before deleting it, so it's taken off the web too")
    if not exports.delete(slug):
        raise HTTPException(status_code=409, detail="Stop this export before deleting it")
    return "deleted"


@app.get("/api/exports/{slug}/download")
def _download_export(slug: str):
    spec = exports.get(slug)
    if not spec or not os.path.isdir(exports.folder(slug)):
        raise HTTPException(status_code=404)
    return StreamingResponse(
        exports.zipped(slug),
        media_type='application/zip',
        headers={'Content-Disposition': f'attachment; filename="{slug}.zip"'}
    )


# an export's site, as it will be once shared, for looking at before sharing it.  Its addresses are
# relative, so it needs the slash at the end
@app.get("/exports/{slug}")
def _export_site_root(slug: str):
    if not exports.get(slug):
        raise HTTPException(status_code=404)
    return RedirectResponse(url=f"{quote(slug)}/")


# HEAD too, which the site asks its zip's size with
@app.api_route("/exports/{slug}/{path:path}", methods=["GET", "HEAD"])
def _export_site(slug: str, path: str):
    full = exports.get(slug) and exports.site_file(slug, path)
    if not full:
        raise HTTPException(status_code=404)
    return FileResponse(full, headers={'Cache-Control': 'no-cache'})


@app.get("/places")
async def _places(request: Request, q: str = ''):
    return templates.TemplateResponse(
        request=request,
        name="places.html",
        context={"places": places.search(q), "query": q, **places.coverage()}
    )


@app.get("/api/places")
async def _search_places(q: str = ''):
    return places.search(q)


class PlaceLabel(BaseModel):
    name: str
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    radius: int = places.DEFAULT_RADIUS
    # moving a name that's already a place here, rather than refusing
    replace: bool = False


class PlaceLabelRename(BaseModel):
    name: str
    new_name: str
    radius: int = None


class PlaceLabelName(BaseModel):
    name: str


class PlaceLabelsRestore(BaseModel):
    # as a change gave it: each name's place before, or None for a name that wasn't one
    previous: dict[str, dict | None]


def label_radius(radius):
    if radius not in places.LABEL_RADII:
        raise HTTPException(status_code=422, detail=f"The distance has to be one of {places.LABEL_RADII}")
    return radius


def place_label_url(name):
    return f"/places/photos?{urlencode({'kind': places.LABEL, 'key': name})}"


@app.get("/api/place-labels")
async def _place_labels():
    return list(places.labels().values())


# naming a place, or moving one that has a name
@app.post("/api/place-labels")
async def _label_place(label: PlaceLabel):
    name = clean_name(label.name)
    if not name:
        raise HTTPException(status_code=422, detail="A name can't be blank")
    if name in places.labels() and not label.replace:
        raise HTTPException(status_code=409, detail=f"There's already a place called {name}")
    previous = places.change_labels({name: {'lat': label.lat, 'lon': label.lon, 'radius': label_radius(label.radius)}})
    return {'name': name, 'url': place_label_url(name), 'previous': previous}


# a new name, a new distance around it, or both
@app.post("/api/place-labels/change")
async def _change_place_label(change: PlaceLabelRename):
    label = places.labels().get(change.name)
    if label is None:
        raise HTTPException(status_code=404, detail="There's no place by that name")
    new_name = clean_name(change.new_name)
    if not new_name:
        raise HTTPException(status_code=422, detail="A name can't be blank")
    if new_name != change.name and new_name in places.labels():
        raise HTTPException(status_code=409, detail=f"There's already a place called {new_name}")
    radius = label['radius'] if change.radius is None else label_radius(change.radius)
    changes = {change.name: None} if new_name != change.name else {}
    previous = places.change_labels({**changes, new_name: {**label, 'radius': radius}})
    return {'name': new_name, 'url': place_label_url(new_name), 'previous': previous}


@app.post("/api/place-labels/delete")
async def _delete_place_label(label: PlaceLabelName):
    if label.name not in places.labels():
        raise HTTPException(status_code=404, detail="There's no place by that name")
    return {'previous': places.change_labels({label.name: None})}


@app.post("/api/place-labels/restore")
async def _restore_place_labels(restore: PlaceLabelsRestore):
    places.change_labels(restore.previous)
    return "saved"


@app.get("/places/map")
async def _places_map(request: Request, kind: str = None, key: str = None, lat: float = None, lon: float = None):
    focus = None
    if lat is not None and lon is not None:
        focus = [[lat, lon], [lat, lon]]
    elif kind and key:
        focus = places.bounds(kind, key)
    return templates.TemplateResponse(request=request, name="places_map.html", context={"focus": focus})


@app.get("/api/places/points")
async def _map_points():
    return places.points()


@app.get("/api/places/area")
async def _map_area(key: str):
    photos, clips = places.in_area(key)
    return {
        'photos': len(photos),
        'movies': len(clips),
        'shown_photos': [
            {
                'id': photo['id'], 'path': photo['path'], 'rotation': photo['rotation'], 'enhanced': photo['enhanced'],
                'month': timeline_month_key(photo['taken'])
            }
            for photo in photos[:places.AREA_PHOTOS]
        ],
        'shown_movies': [{'path': clip['path'], 'title': clip.get('title')} for clip in clips[:places.AREA_MOVIES]]
    }


@app.get("/places/photos")
async def _place_photos(request: Request, kind: str, key: str):
    place = places.describe(kind, key)
    if place is None:
        return RedirectResponse(url='/places')
    paths = places.paths_at(kind, key)
    return timeline_page(
        request,
        place['label'],
        {'place_kind': kind, 'place_key': key},
        back_url="/places/map" if kind == places.AREA else "/places",
        back_label="Map" if kind == places.AREA else "Places",
        # a named place can be renamed, made bigger or smaller, or have its name taken away
        place_label=places.labels().get(key) if kind == places.LABEL else None,
        label_radii=places.LABEL_RADII,
        map_url=None if kind == places.AREA or not places.bounds(kind, key) else f"/places/map?{urlencode({'kind': kind, 'key': key})}",
        # newest first, with their own heading, since a movie has no place among a year's photos
        movies=[
            {**clip, 'url': f"/movies?{urlencode({'path': clip['path']})}"}
            for clip in reversed(movies.clips())
            if clip['path'] in paths
        ]
    )


@app.get("/api/info")
async def _photo_info(path: str):
    details = info.photo_info(path)
    if details is None:
        raise HTTPException(status_code=404, detail="That photo isn't in the index")
    # what a page needs to follow a change of date
    shown = library_photo({'taken': details['taken_raw'], 'date_assigned': details['date_assigned']})
    return {**details, 'when': shown['when']}


UNDATED_YEAR = 'Undated'


def photo_year(photo):
    year = (photo['taken'] or '')[:4]
    return year if year.isdigit() and int(year) >= exif.LIBRARY_EARLIEST_YEAR else UNDATED_YEAR


def clean_name(name):
    # a name is part of its page's address, where a slash would mean something else
    return ' '.join(name.split()).replace('/', '-')


@app.post("/api/people/faces")
async def _name_faces(names: FaceNames):
    return {'previous': people.set_names(names.face_ids, clean_name(names.name), names.checked)}


@app.post("/api/people/faces/clear")
async def _clear_face_names(faces_to_clear: FaceIds):
    return {'previous': people.clear_names(faces_to_clear.face_ids)}


@app.post("/api/people/rename")
async def _rename_person(rename: PersonRename):
    new_name = clean_name(rename.new_name)
    if not new_name:
        raise HTTPException(status_code=422, detail="A name can't be blank")
    previous = people.rename(rename.name, new_name)
    if previous is None and rename.name != new_name:
        raise HTTPException(status_code=404, detail="There's nobody by that name")
    return {'name': new_name, 'previous': previous or {}}


@app.post("/api/people/remove")
async def _remove_person(person: PersonName):
    previous = people.remove(person.name)
    if previous is None:
        raise HTTPException(status_code=404, detail="There's nobody by that name")
    return {'previous': previous}


@app.post("/api/people/cover")
async def _set_person_cover(choice: PersonCover):
    previous = people.set_cover(choice.name, choice.face_id)
    if previous is False:
        raise HTTPException(status_code=422, detail="That face isn't this person's")
    return {'previous': previous}


# what the viewer draws boxes from.  A query parameter, since a photo's id can hold anything
@app.get("/api/photo-faces")
async def _photo_faces(photo_id: str):
    if exif.is_hidden_id(photo_id):
        return []
    update_hidden_faces()
    return people.photo_faces(photo_id, include_suggestions=True)


class PhotoPeople(BaseModel):
    name: str
    photo_ids: list[str]
    tagged: bool = True


# someone in photos without a face to go on, or taking that back off
@app.post("/api/photo-people")
async def _tag_person(change: PhotoPeople):
    name = clean_name(change.name)
    if not name:
        raise HTTPException(status_code=422, detail="A name can't be blank")
    if not change.tagged:
        return {'name': name, 'previous': people.untag_person(change.photo_ids, name)}
    # hidden ones too, which can be tagged from the Hidden folder
    photos = exif.photos_with_ids(change.photo_ids, hidden=True)
    return {'name': name, 'added': people.tag_person(photos, name)}


class TagName(BaseModel):
    name: str


class TagPhotos(BaseModel):
    name: str
    photo_ids: list[str]
    tagged: bool = True


class TagRename(BaseModel):
    name: str
    new_name: str


class TagRestore(BaseModel):
    # as the change being undone gave it: each tag's photos, or None for one that didn't exist
    previous: list[dict]


def tag_name(name):
    name = clean_name(name)
    if not name:
        raise HTTPException(status_code=422, detail="A tag can't be blank")
    return name


@app.post("/api/tags")
async def _create_tag(tag: TagName):
    name = tag_name(tag.name)
    tags.create(name)
    return {'name': name}


@app.get("/api/photo-tags")
async def _photo_tags(photo_id: str):
    if exif.is_hidden_id(photo_id):
        return []
    return tags.of_photo(photo_id)


@app.post("/api/tags/photos")
async def _tag_photos(change: TagPhotos):
    name = tag_name(change.name)
    return {'name': name, 'changed': tags.set_photos(name, change.photo_ids, change.tagged)}


@app.post("/api/tags/rename")
async def _rename_tag(rename: TagRename):
    new_name = tag_name(rename.new_name)
    previous = tags.rename(rename.name, new_name)
    if previous is None:
        raise HTTPException(status_code=404, detail="There's no tag by that name")
    return {'name': new_name, 'previous': previous}


@app.post("/api/tags/delete")
async def _delete_tag(tag: TagName):
    previous = tags.delete(tag.name)
    if previous is None:
        raise HTTPException(status_code=404, detail="There's no tag by that name")
    return {'previous': previous}


@app.post("/api/tags/restore")
async def _restore_tags(restore: TagRestore):
    tags.restore(restore.previous)
    return "saved"


@app.post("/api/people/faces/checked")
async def _check_faces(faces_checked: FacesChecked):
    people.set_checked(faces_checked.face_ids, faces_checked.checked)
    return "saved"


@app.post("/api/people/faces/not-person")
async def _faces_not_person(faces_not_person: FacesNotPerson):
    people.set_not_person(faces_not_person.face_ids, faces_not_person.name, faces_not_person.not_person)
    return "saved"


@app.get("/api/people/comparing")
async def _people_comparing(kind: str, name: str):
    return {'working': people.comparison_working(kind, name)}


@app.get("/api/people/status")
async def _people_status():
    update_hidden_faces()
    return people.status()


@app.post("/api/people/status")
async def _start_finding_people():
    if not people.start(people.to_scan(exif.photos_with_faces())):
        raise HTTPException(status_code=409, detail="Already finding people")
    return people.status()


@app.delete("/api/people/status")
async def _stop_finding_people():
    if not people.job.cancel():
        raise HTTPException(status_code=409, detail="Not finding people")
    return people.status()


@app.post("/api/people/faces/restore")
async def _restore_face_names(restore: FaceNamesRestore):
    people.restore_names(restore.previous, restore.checked)
    return "saved"


# not async: making one is slow, and would otherwise hold up every other request
@app.get("/api/face/{face_id}")
def _face(face_id: str):
    try:
        cached = people.crop(face_id)
    except Exception as e:
        logger.warning(f"Can't make a picture of face {face_id}: {e}")
        cached = None
    if cached is None:
        raise HTTPException(status_code=404, detail="Face not available")
    return FileResponse(cached, media_type='image/jpeg', headers=IMAGE_CACHE_HEADERS)


class DateAssignment(BaseModel):
    photo_ids: list[str]
    date: datetime.date


class DateRestore(BaseModel):
    # what /api/dates said the dates were before: as stored, or '' for the photo's own date
    previous: dict[str, str]


@app.post("/api/dates")
async def _assign_date(assignment: DateAssignment):
    if not valid_photo_date(assignment.date):
        raise HTTPException(
            status_code=422,
            detail=f"The date has to be from {exif.LIBRARY_EARLIEST_YEAR} up to today"
        )
    return {'previous': exif.assign_date(assignment.photo_ids, assignment.date)}


class TakenChange(BaseModel):
    photo_id: str
    taken: datetime.datetime


# one photo's exact date and time, as library_photo describes it
@app.post("/api/photo-date")
async def _set_taken(change: TakenChange):
    if not valid_photo_date(change.taken.date()):
        raise HTTPException(
            status_code=422,
            detail=f"The date has to be from {exif.LIBRARY_EARLIEST_YEAR} up to today"
        )
    previous = exif.set_taken(change.photo_id, change.taken)
    taken = change.taken.strftime('%Y:%m:%d %H:%M:%S')
    return {'previous': previous, **library_photo({'taken': taken, 'date_assigned': False}), 'taken': taken}


class PhotoIds(BaseModel):
    photo_ids: list[str]


# back to the dates in the photos' files
@app.post("/api/dates/own")
async def _own_dates(photos: PhotoIds):
    previous = exif.own_dates(photos.photo_ids)
    # what each changed one's date is now, as a page follows a change of date
    taken = exif.own_taken(list(previous))
    return {
        'previous': previous,
        'photos': {
            photo_id: {'taken': value, 'when': library_photo({'taken': value, 'date_assigned': False})['when']}
            for photo_id, value in taken.items()
        }
    }


class LocationChange(BaseModel):
    photo_ids: list[str]
    # a point, or neither for the photos having none
    lat: float = Field(default=None, ge=-90, le=90)
    lon: float = Field(default=None, ge=-180, le=180)
    # what their files say instead
    own: bool = False


class LocationRestore(BaseModel):
    # as /api/locations gave it
    previous: dict[str, str]


@app.post("/api/locations")
async def _set_locations(change: LocationChange):
    if change.own:
        value = ''
    elif change.lat is not None and change.lon is not None:
        value = places.point_value(change.lat, change.lon)
    else:
        value = exif.NO_LOCATION
    return {'previous': exif.set_locations(change.photo_ids, value)}


@app.post("/api/locations/restore")
async def _restore_locations(restore: LocationRestore):
    exif.restore_locations(restore.previous)
    return "saved"


@app.get("/api/towns")
async def _towns(q: str = ''):
    # with nothing typed, only the named places, which needs no list of towns
    return await run_in_threadpool(places.search_towns, q)


# every undated photo in a list whose folder's name says when it's from, such as "2002.03.11 -
# Escalante", dated by it.  Those in folders with the same date are dated together, keeping their order
@app.post("/api/dates/folders")
async def _date_from_folders(request: Request):
    by_date = {}
    for photo in timeline_month_photos(UNDATED_KEY, timeline_filters(request.query_params)):
        if photo['suggested']:
            by_date.setdefault(photo['suggested']['date'], []).append(photo['id'])
    previous = {}
    for date, photo_ids in by_date.items():
        previous.update(exif.assign_date(photo_ids, datetime.date.fromisoformat(date)))
    return {'previous': previous, 'dated': len(previous), 'months': sorted({date[:7] for date in by_date})}


@app.post("/api/dates/restore")
async def _restore_dates(restore: DateRestore):
    for value in restore.previous.values():
        if value and not re.fullmatch(r'\d{4}:\d{2}:\d{2} \d{2}:\d{2}:\d{2}', value):
            raise HTTPException(status_code=422, detail="Not a date from /api/dates")
    exif.restore_dates(restore.previous)
    return "saved"


@app.get("/api/faces")
async def _faces_status():
    return {**faces.job.status(), **exif.face_counts(), 'indexed_photos': exif.count()}


@app.post("/api/faces")
async def _start_faces():
    if not faces.job.start(exif.photos_to_check_for_faces(), exif.FACES_CSV):
        raise HTTPException(status_code=409, detail="Already checking for faces")
    return "started"


@app.delete("/api/faces")
async def _stop_faces():
    if not faces.job.cancel():
        raise HTTPException(status_code=409, detail="Not checking for faces")
    return "stopping"


def movie_filters(tag, person, place_kind, place_key):
    # as the library's, though tags and people are always all needed
    place = places.describe(place_kind, place_key) if place_kind and place_key else None
    tag, person = [name for name in tag if name], [name for name in person if name]
    return {
        key: value
        for key, value in (('tag', tag), ('person', person), ('place_kind', place and place_kind), ('place_key', place and place_key))
        if value
    }, place


@app.get("/movies")
async def _movies_page(
    request: Request,
    tag: list[str] = Query(default=[]),
    person: list[str] = Query(default=[]),
    place_kind: str = None,
    place_key: str = None
):
    filters, place = movie_filters(tag, person, place_kind, place_key)
    return templates.TemplateResponse(
        request=request,
        name="movies.html",
        context={
            "filters": filters,
            "place": place,
            "filter_tags": filters.get('tag', []),
            "filter_people": filters.get('person', []),
            "tag_names_shown": tags.names(),
            "today": datetime.date.today().isoformat(),
            # only those found in a video, so that choosing one always finds something
            "known_names": people.names_in_videos() if people.available() else []
        }
    )


@app.get("/api/movies")
async def _movies(
    tag: list[str] = Query(default=[]),
    person: list[str] = Query(default=[]),
    place_kind: str = None,
    place_key: str = None
):
    filters, _ = movie_filters(tag, person, place_kind, place_key)
    who = people.video_people() if people.available() else {}
    clips = [{**clip, 'people': who.get(clip['id'], [])} for clip in movies.clips()]
    for name in filters.get('tag', []):
        tagged = set(tags.photo_ids(name))
        clips = [clip for clip in clips if clip['id'] in tagged]
    for name in filters.get('person', []):
        clips = [clip for clip in clips if name in clip['people']]
    if filters.get('place_kind'):
        located = places.paths_at(filters['place_kind'], filters['place_key'])
        clips = [clip for clip in clips if clip['path'] in located]
    return clips


class MovieHidden(BaseModel):
    id: str
    hidden: bool


@app.post("/api/movies/hidden")
async def _set_movie_hidden(change: MovieHidden):
    exif.set_movie_hidden(change.id, change.hidden)
    return "saved"


class MovieDate(BaseModel):
    id: str
    # None for the movie's own
    date: datetime.date | None = None


@app.post("/api/movies/date")
async def _set_movie_date(change: MovieDate):
    if change.date and not valid_photo_date(change.date):
        raise HTTPException(
            status_code=422,
            detail=f"The date has to be from {exif.LIBRARY_EARLIEST_YEAR} up to today"
        )
    if not any(clip['id'] == change.id for clip in movies.clips()):
        raise HTTPException(status_code=404, detail="There's no video with that ID")
    previous = exif.set_movie_date(change.id, change.date.isoformat() if change.date else '')
    clip = next(clip for clip in movies.clips() if clip['id'] == change.id)
    # what it had before, to undo with, and when it's from now
    return {
        'previous': previous or None,
        **{key: clip[key] for key in ('taken', 'precision', 'date_assigned')}
    }


class MovieRotation(BaseModel):
    id: str
    rotation: Rotation


# turned only where it's shown here: the file itself, and what a shared link plays, stay as filmed
@app.post("/api/movies/rotation")
async def _set_movie_rotation(change: MovieRotation):
    exif.set_movie_rotation(change.id, change.rotation)
    return "saved"


@app.delete("/api/movie{path:path}")
async def _delete_movie(path: str):
    files = movies.files_of(library_path(path))
    if files is None:
        raise HTTPException(status_code=404)
    # only these files: a photo with the same name as a video isn't part of it, unlike a Live
    # Photo's clip, and a large movie takes minutes to copy to the trash on another volume
    moved = await run_in_threadpool(trash.discard_files, files)
    if not moved:
        raise HTTPException(status_code=404)
    exif.record_deleted(moved)
    return {'files': moved}


@app.get("/api/poster{path:path}")
def _poster(path: str, size: Literal['M', 'XL'] = 'M', rotate: int = Depends(rotation_param)):
    return cached_image(lambda video, rotation, enhanced: thumbs.video_poster(video, size, rotation), path, rotate)


# declared after /api/movies, which this would otherwise also match
@app.get("/api/movie{path:path}")
def _movie(path: str, hevc: bool = True, copy: bool = False):
    file = movies.playable_file(library_path(path), hevc, copy)
    if file is None:
        raise HTTPException(status_code=404)
    # browsers play .mov files they've been told are .mp4, which is the same format underneath,
    # and some won't try them otherwise
    return FileResponse(file, media_type='video/mp4', headers=IMAGE_CACHE_HEADERS)


class DuplicateChoice(BaseModel):
    # the copies to keep, of which the first takes over what the hidden ones had
    keep: list[str]
    photo_ids: list[str]


class DuplicatesShown(BaseModel):
    photo_ids: list[str]


class DuplicateDecision(BaseModel):
    id: str
    status: Literal['approved', 'rejected', 'unreviewed']
    favorite: bool
    # '' for no decision about it as a copy
    handled: Literal['', 'hidden', 'kept']


class DuplicatesRestored(BaseModel):
    previous: list[DuplicateDecision]


@app.get("/duplicates")
async def _duplicates_page(request: Request, photo: str | None = None, embed: bool = False):
    # with a photo, only that photo and what may be copies of it, as the library's viewer opens it
    counts = {'possible': 0, 'hidden_groups': 0, 'hidden': 0} if photo else duplicates.page()
    return templates.TemplateResponse(
        request=request,
        name="duplicates.html",
        context={**counts, 'photo': photo, 'embed': embed}
    )


@app.get("/api/duplicates")
async def _duplicates_status():
    return duplicates.status()


@app.post("/api/duplicates")
async def _start_duplicates():
    if not duplicates.start():
        raise HTTPException(status_code=409, detail="Already looking for duplicates")
    return "started"


@app.delete("/api/duplicates")
async def _stop_duplicates():
    if not duplicates.job.cancel():
        raise HTTPException(status_code=409, detail="Not looking for duplicates")
    return "stopping"


# what may be copies of a photo, to compare it with side by side
@app.get("/api/duplicates/candidates")
async def _duplicate_candidates(photo_id: str):
    found = duplicates.candidates(photo_id)
    if found is None:
        raise HTTPException(status_code=404, detail="That photo isn't in the index")
    return found


# the groups waiting for a decision, to go through one at a time
@app.get("/api/duplicates/review")
async def _duplicates_to_review():
    return duplicates.to_review()


# a photo and what may be copies of it, to decide about as one group
@app.get("/api/duplicates/photo")
async def _duplicates_of_photo(photo_id: str, everything: bool = False):
    found = duplicates.for_photo(photo_id, everything)
    if found is None:
        raise HTTPException(status_code=404, detail="That photo isn't in the index")
    return found


@app.get("/api/duplicates/hidden")
async def _hidden_duplicates(offset: int = 0, limit: int = Query(30, ge=1, le=200)):
    return duplicates.hidden_groups(max(offset, 0), limit)


# each returns what it changed, for undoing it, and how the group stands now
@app.post("/api/duplicates/keep")
async def _keep_duplicate(choice: DuplicateChoice):
    return duplicates.keep(choice.keep, choice.photo_ids)


@app.post("/api/duplicates/show")
async def _show_duplicates(shown: DuplicatesShown):
    return duplicates.show(shown.photo_ids)


# every decision about copies taken back and made again by the current rules
@app.post("/api/duplicates/reset")
async def _reset_duplicates():
    if duplicates.job.running():
        raise HTTPException(status_code=409, detail="Wait for the duplicate check to finish")
    return duplicates.reset()


@app.post("/api/duplicates/restore")
async def _restore_duplicates(restored: DuplicatesRestored):
    return {'group': duplicates.restore([decision.model_dump() for decision in restored.previous])}


def slides(df, bursts=None):
    return df.assign(
        date=df['DateTimeOriginal'].map(
            lambda d: d.split(' ')[0].replace(':', '/')
        ),
        burst=df['photo_id'].map(lambda photo_id: (bursts or {}).get(photo_id, []))
    )[[
        'SourceFile', 'date', 'photo_id', 'favorite', 'rotation', 'enhanced', 'review_status', 'burst'
    ]].to_dict(orient='records')


def kiosk_photos(min_pics):
    date = datetime.date.today()
    # photos from other dates, recent ones included, would make up the numbers while today's wait
    # unseen, so a date with photos to review shows only its own approved ones until they're decided
    fill_in = not exif.review_counts(date_filter(date, True))[exif.UNREVIEWED]
    recent = slides(*exif.recent_photos(recent_range(KIOSK_RECENT_DAYS), KIOSK_RECENT_PHOTOS)) if fill_in else []
    recent_ids = {pic['photo_id'] for pic in recent}
    pics = []
    offs = 0
    # search up to +/- 10 days for images until we get to the minimum
    # number requested
    while len(pics) < min_pics and offs < (10 if fill_in else 1):
        for sign in (-1, 1) if offs else (1,):
            dt = date + datetime.timedelta(days=offs * sign)
            df = exif.select_photos(f"%{dt.month:02d}:{dt.day:02d} ")
            if len(df):
                pics.extend(slides(sample_across_years(df, len(df))))
        offs += 1
    # a frame should have something to show, unless what's missing is today's to review
    if fill_in and len(pics) < min_pics:
        pics.extend(slides(exif.stand_in_photos(
            [*recent_ids, *(pic['photo_id'] for pic in pics)],
            KIOSK_STAND_INS,
            date.isoformat()
        )))
    others = (pic for pic in pics if pic['photo_id'] not in recent_ids)
    # taking turns, so that neither has to wait for the other, which can be a long list, to finish
    return [pic for pic in itertools.chain(*itertools.zip_longest(recent, others)) if pic]


@app.get("/api/kiosk/photos")
async def _kiosk_photos(min_pics: int = 20):
    return kiosk_photos(min_pics)


@app.get("/kiosk")
async def _kiosk(request: Request, refresh_secs: int = 300, min_pics: int = 20):
    date = datetime.date.today()
    images = kiosk_photos(min_pics)
    return templates.TemplateResponse(
        request=request,
        name="kiosk.html",
        context={
            "refresh_secs": refresh_secs,
            "min_pics": min_pics,
            "review_url": review_url(date, True, kiosk=request.url.query, recent_days=KIOSK_RECENT_DAYS),
            "today": date.isoformat(),
            "to_review": kiosk_to_review(date),
            "photos_version": exif.photos_version(),
            "build": PAGE_BUILD,
            "images": images,
            # behind the link to review, while today has nothing approved to show
            "backgrounds": [] if images else exif.favorite_photos(KIOSK_STAND_INS),
            # what's keeping the frame empty, on a date in any year
            "today_to_review": 0 if images else exif.review_counts(date_filter(date, True))[exif.UNREVIEWED]
        }
    )


@app.get("/")
async def _index(request: Request, response_class=HTMLResponse):
    # relative, since behind the proxy this app sees http and an absolute url would say so
    return RedirectResponse(url='/library')


# browsers and iOS also look for these at the root, without being told where they are
@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
async def _apple_touch_icon():
    return FileResponse(f"{STATIC_DIR}/apple-touch-icon.png")


# served from the root because that decides which pages it can cover: all those the frame can reach
@app.get("/kiosk-sw.js", include_in_schema=False)
async def _kiosk_service_worker():
    return FileResponse(
        f"{STATIC_DIR}/kiosk-sw.js",
        media_type='text/javascript',
        headers={'Cache-Control': 'no-cache'}
    )


@app.get("/favicon.ico", include_in_schema=False)
async def _favicon():
    return FileResponse(f"{STATIC_DIR}/favicon.ico")
