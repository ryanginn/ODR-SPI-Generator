"""Configuration backup and restore as a zip file.

A backup holds config.json (settings, ensemble, stations with their bearers,
logos, EPG programmes and feed settings, EPG templates and, optionally, user
accounts) plus media/<sha256>.<ext> for every stored logo image.

Reading a backup treats the zip as untrusted: only the expected member names
are accepted, sizes are capped before and while decompressing, nothing is
written to disk by a member's name, and every image must decode and match
the SHA-256 in its name. Field validation happens in the API layer with the
same validators the web forms use."""

import hashlib
import io
import json
import re
import time
import zipfile

from PIL import Image

from . import __version__, db, media

FORMAT = 1
MAX_MEMBERS = 5000
MAX_CONFIG_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 300 * 1024 * 1024
_MEDIA_NAME = re.compile(r"^media/([0-9a-f]{64})\.(png|jpg)$")

SETTING_KEYS = ("mux_name", "optimise_logos", "output_path", "bitrate", "packet_address", "datagroup_mode",
                "write_mode", "refresh_mode", "refresh_time", "refresh_interval_hours", "epg_days", "timezone",
                "allow_private_urls", "session_hours", "mux")
SERVICE_KEYS = ("short_name", "medium_name", "long_name", "short_description", "long_description", "website",
                "enabled", "sort", "epg_enabled", "epg_feed_url", "epg_feed_channel")
PROGRAMME_KEYS = ("title", "short_title", "description", "kind", "days", "date", "start_time", "duration",
                  "valid_from", "valid_to")
LOGO_KEYS = ("width", "height", "source", "url", "file", "mime")


class BackupError(ValueError):
    pass


def export_zip(include_users=False):
    """Build the backup. Returns (bytes, filename)."""
    templates = db.q("SELECT * FROM feed_templates ORDER BY name COLLATE NOCASE")
    tpl_names = {r["id"]: r["name"] for r in templates}
    owners = {}
    for r in db.q("SELECT us.service_id, u.username FROM user_services us JOIN users u ON u.id = us.user_id"):
        owners.setdefault(r["service_id"], []).append(r["username"])
    logos = db.q("SELECT * FROM logos ORDER BY owner_id, width, height")
    files = {l["file"] for l in logos if l["file"]}

    services = []
    for s in db.q("SELECT * FROM services ORDER BY sort, id"):
        out = {k: s[k] for k in SERVICE_KEYS}
        out["genres"] = json.loads(s["genres"])
        out["bearers"] = json.loads(s["bearers"])
        ftype = s["epg_feed_type"]
        if ftype.startswith("tpl:"):  # templates are referenced by name, ids differ between installs
            out["epg_feed_type"], out["epg_feed_template"] = "template", tpl_names.get(int(ftype[4:]), "")
        else:
            out["epg_feed_type"] = ftype
        out["logos"] = [{k: l[k] for k in LOGO_KEYS} for l in logos if l["owner_id"] == s["id"]]
        out["programmes"] = [dict({k: p[k] for k in PROGRAMME_KEYS}, genres=json.loads(p["genres"]))
                             for p in db.q("SELECT * FROM programmes WHERE service_id = ? ORDER BY id", (s["id"],))]
        out["owners"] = owners.get(s["id"], [])
        services.append(out)

    settings = db.all_settings()
    config = {
        "format": FORMAT, "app": "MPBNL SPI WebFrontend", "version": __version__,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "settings": {k: settings[k] for k in SETTING_KEYS},
        "ensemble": settings["ensemble"],
        "ensemble_logos": [{k: l[k] for k in LOGO_KEYS} for l in logos if l["owner_id"] == 0],
        "services": services,
        "feed_templates": [json.loads(r["definition"]) for r in templates],
    }
    if include_users:
        config["users"] = [{k: u[k] for k in ("username", "display_name", "role", "can_apply", "disabled",
                                               "pw_hash")}
                           for u in db.q("SELECT * FROM users ORDER BY username COLLATE NOCASE")]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("config.json", json.dumps(config, ensure_ascii=False, indent=1))
        for name in sorted(files):
            try:
                z.writestr(f"media/{name}", media.read(name), compress_type=zipfile.ZIP_STORED)
            except (OSError, ValueError):
                pass  # a missing file is reported as a missing logo on restore
    label = re.sub(r"[^A-Za-z0-9._-]+", "-", (settings.get("mux_name") or settings["ensemble"].get("medium_name")
                                              or "spi")).strip("-") or "spi"
    return buf.getvalue(), f"{label}-backup-{time.strftime('%Y%m%d-%H%M')}.zip"


def _read(z, info, limit):
    if info.file_size > limit:
        raise BackupError(f"{info.filename} is too large.")
    with z.open(info) as f:
        data = f.read(limit + 1)  # do not trust the declared size
    if len(data) > limit:
        raise BackupError(f"{info.filename} is too large.")
    return data


def read_zip(raw: bytes):
    """Return (config dict, {media name: bytes}) from an uploaded backup."""
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise BackupError("That file is not a zip archive.")
    with z:
        infos = z.infolist()
        if len(infos) > MAX_MEMBERS:
            raise BackupError("The backup has too many files.")
        if sum(i.file_size for i in infos) > MAX_TOTAL_BYTES:
            raise BackupError("The backup is too large once unpacked.")
        config, files = None, {}
        for info in infos:
            if info.is_dir():
                continue
            if info.filename == "config.json":
                try:
                    config = json.loads(_read(z, info, MAX_CONFIG_BYTES).decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    raise BackupError("config.json is not valid JSON.")
                continue
            m = _MEDIA_NAME.match(info.filename)
            if not m:
                continue  # ignore anything unexpected rather than touching it
            data = _read(z, info, media.MAX_LOGO_BYTES)
            if hashlib.sha256(data).hexdigest() != m.group(1):
                raise BackupError(f"{info.filename} is damaged (checksum mismatch).")
            try:
                img = Image.open(io.BytesIO(data))
                img.load()
                if img.format != ("PNG" if m.group(2) == "png" else "JPEG"):
                    raise ValueError
            except Exception:
                raise BackupError(f"{info.filename} is not a valid image.")
            files[info.filename[len("media/"):]] = data
    if not isinstance(config, dict):
        raise BackupError("This zip has no config.json - is it a backup from this program?")
    if config.get("format") != FORMAT:
        raise BackupError(f"Unsupported backup format {config.get('format')!r}.")
    for key, kind in (("settings", dict), ("ensemble", dict), ("ensemble_logos", list), ("services", list),
                      ("feed_templates", list)):
        if not isinstance(config.get(key, kind()), kind):
            raise BackupError(f"config.json: '{key}' has the wrong type.")
    if len(config.get("services", [])) > 1000 or len(config.get("feed_templates", [])) > 200:
        raise BackupError("The backup has too many stations or templates.")
    return config, files
