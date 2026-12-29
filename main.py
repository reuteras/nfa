#!/usr/bin/env python3
"""nfa - nfstream for Arkime."""

import configparser
import json
import logging
import os
import re
import sys
import tempfile
import threading
import typing
import urllib.parse as ul
from pathlib import Path

import dateutil.parser as dp
import requests
from fastapi import FastAPI, HTTPException
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.staticfiles import StaticFiles
from nfstream import NFStreamer
from pydantic_settings import BaseSettings
from requests.auth import HTTPBasicAuth
from starlette.responses import Response
from urllib3 import disable_warnings
from urllib3.exceptions import InsecureRequestWarning

config = configparser.ConfigParser()
config.read("config.ini")
session = requests.Session()
session.verify = False
disable_warnings(category=InsecureRequestWarning)

# NFStreamer forks worker processes; only run one at a time.
nfstream_lock = threading.Lock()


class _JsonFormatter(logging.Formatter):
    """JSON log formatter for structured logging in container environments."""

    def format(self, record: logging.LogRecord) -> str:
        """Format log record as a JSON string."""
        data: dict[str, str] = {
            "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%SZ"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(data)


def _setup_logger() -> logging.Logger:
    """Set up and return the nfa logger for container environments.

    Log level is resolved in priority order: LOG_LEVEL env var > config.ini [logging] level > INFO.
    Logs are written to stdout as JSON for consumption by container log aggregators.
    """
    config_level = "INFO"
    try:
        config_level = config["logging"]["level"]
    except KeyError:
        pass
    log_level_str = os.environ.get("LOG_LEVEL", config_level)
    log_level = getattr(logging, log_level_str.upper(), logging.INFO)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())

    logging.basicConfig(level=log_level, handlers=[handler])
    return logging.getLogger("nfa")


logger = _setup_logger()


# pylint: disable=R0903
class PrettyJSONResponse(Response):
    """Class to pretty print json response."""

    media_type = "application/json"

    def render(self, content: typing.Any) -> bytes:
        """Render function for PrettyJSONResponse."""
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            indent=4,
            separators=(", ", ":"),
        ).encode("utf-8")


# pylint: disable=R0903
class Settings(BaseSettings):
    """Settings class."""

    api_username: str = "username"
    api_password: str = "password"
    api_url: str = "http://server.example.com:8009"
    api_pcap_url: str = ""
    api_port: str = "8005"
    api_proto: str = "http://"
    api_tempdir: str = "tmp"

    if config["api"]["username"] != "":
        api_username = config["api"]["username"]
    if config["api"]["password"] != "":
        api_password = config["api"]["password"]
    if config["api"]["url"] != "":
        api_url = config["api"]["url"]
    # Allow domain to be empty
    api_domain: str = config["api"]["domain"]
    api_multi: bool = config["api"].getboolean("multi", True)

    if config["api"]["port"] != "":
        api_port = config["api"]["port"]
    if config["api"]["proto"] != "":
        api_proto = config["api"]["proto"]
    if config["api"]["tempdir"] != "":
        api_tempdir = config["api"]["tempdir"]
    try:
        api_pcap_url = config["api"]["pcap_url"]
    except KeyError:
        api_pcap_url = ""


settings = Settings()
logger.info(
    "Settings loaded: url=%s pcap_url=%s multi=%s username=%s",
    settings.api_url,
    settings.api_pcap_url,
    settings.api_multi,
    settings.api_username,
)
app = FastAPI(docs_url=None, redoc_url=None)

app.mount("/static", StaticFiles(directory="static"), name="static")


def date_to_timestamp(parsetime):
    """Return unix timestamp from ISO 8601 date."""
    try:
        parsed_time = dp.parse(parsetime)
        timestamp = int(parsed_time.timestamp())
    except (ValueError, OverflowError) as error:
        raise HTTPException(status_code=400, detail="Invalid date: " + parsetime) from error
    return str(timestamp)


def clean_root_id(input_id):
    """If root_id includes a : remove it and everything before it."""
    if re.search(r":", input_id):
        return input_id.split(":")[1]
    if re.search(r"@", input_id):
        return input_id.split("@")[1]
    return input_id


def _node_url(node: str) -> str:
    """Return the base url for an Arkime node.

    The node name comes from the request, so only allow host name characters. Otherwise it could
    change which host the request, including the Arkime credentials, is sent to.
    """
    if not re.fullmatch(r"[A-Za-z0-9._-]+", node):
        raise HTTPException(status_code=400, detail="Invalid node name")
    return settings.api_proto + node + settings.api_domain + ":" + settings.api_port


def _single_url() -> str:
    """Return api_url, with api_port added if the url doesn't already have a port."""
    if ul.urlsplit(settings.api_url).port is None:
        return settings.api_url + ":" + settings.api_port
    return settings.api_url


def query_arkime(start, stop, query, field):
    """Query Arkime API."""
    base_url = settings.api_url + "/unique.txt?graphType=lpHisto&seriesType=bars&length=50"

    query_url = (
        base_url
        + "&startTime="
        + start
        + "&stopTime="
        + stop
        + "&expression="
        + ul.quote_plus(query)
        + "&exp="
        + field
    )

    logger.debug("Querying Arkime: field=%s query=%s username=%s", field, query, settings.api_username)
    try:
        if settings.api_multi:
            result = requests.get(
                query_url, verify=False, timeout=60, auth=HTTPBasicAuth(settings.api_username, settings.api_password)
            )
        else:
            result = requests.get(query_url, verify=False, timeout=60)
    except requests.RequestException as error:
        logger.error("Arkime query failed for query=%s: %s", query, error)
        raise HTTPException(status_code=503, detail="Failed to query Arkime") from error
    if result.status_code != requests.codes.ok:
        www_auth = result.headers.get("WWW-Authenticate", "not present")
        logger.error(
            "Arkime query failed: HTTP %s - WWW-Authenticate: %s - %s",
            result.status_code,
            www_auth,
            result.content.decode(),
        )
        raise HTTPException(status_code=404, detail="Item not found")
    return result.content.decode()


def get_rootid_from_sessionid(start, stop, session_id):
    """If there is a rootid for the id return that."""
    root_id = query_arkime(start, stop, "id == " + session_id, "rootId").strip()

    return root_id or session_id


def _fetch_pcap(base_url, start, stop, query):
    """Fetch PCAP data from Arkime. Returns response, or raises HTTPException on connection errors."""
    url = base_url + "&startTime=" + start + "&stopTime=" + stop + "&expression=" + ul.quote_plus(query)
    try:
        if settings.api_multi:
            return requests.get(
                url, verify=False, timeout=300, auth=HTTPBasicAuth(settings.api_username, settings.api_password)
            )
        return requests.get(url, verify=False, timeout=300)
    except (requests.ConnectionError, requests.HTTPError, requests.Timeout) as error:
        logger.error("PCAP fetch failed for query=%s: %s", query, error)
        raise HTTPException(status_code=503, detail="Failed to retrieve PCAP from Arkime") from error


def _pcap_response_ok(response, query):
    """Return True if the response contains usable PCAP data."""
    if response.status_code != requests.codes.ok:
        logger.debug("PCAP query returned HTTP %s for query=%s: %s", response.status_code, query, response.content.decode(errors="replace"))
        return False
    if len(response.content) == 0:
        logger.debug("PCAP query returned 0 bytes for query=%s", query)
        return False
    return True


def retrive_pcap_from_sessionid(time_range, node, rootid, session_id=None, limit=2000):
    """Retrieve pcap for id and save it as a unique file in tempdir. The caller removes the file."""
    start, stop = time_range
    if settings.api_pcap_url:
        base_url = settings.api_pcap_url
    elif settings.api_multi:
        base_url = _node_url(node)
    else:
        base_url = _single_url()
    base_url += "/sessions.pcap?length=" + str(limit)

    logger.debug("Fetching PCAP for rootid=%s node=%s", rootid, node)
    query = "rootId == " + rootid
    pcap_data = _fetch_pcap(base_url, start, stop, query)

    if not _pcap_response_ok(pcap_data, query) and session_id:
        query = "id == " + session_id
        logger.warning("rootId query failed, retrying with %s", query)
        pcap_data = _fetch_pcap(base_url, start, stop, query)

    if not _pcap_response_ok(pcap_data, query):
        logger.error("PCAP download failed for rootid=%s session_id=%s: HTTP %s", rootid, session_id, pcap_data.status_code)
        raise HTTPException(status_code=503, detail="Arkime returned no PCAP data (files may have been purged)")

    with tempfile.NamedTemporaryFile(dir=settings.api_tempdir, suffix=".pcap", delete=False) as output:
        output.write(pcap_data.content)
    logger.info("PCAP saved: %s (%d bytes)", output.name, len(pcap_data.content))
    return Path(output.name)


def get_nfstream_info(input_id, iso_start, iso_stop, node):
    """Returns the nfstream result for the first flow (and only flow) in the pcap."""
    nfstream_result = {}

    logger.info("Processing request: id=%s node=%s start=%s stop=%s", input_id, node, iso_start, iso_stop)
    start = date_to_timestamp(iso_start)
    stop = date_to_timestamp(iso_stop)
    session_id = clean_root_id(input_id)
    root_id = get_rootid_from_sessionid(start, stop, session_id)
    pcap_file = retrive_pcap_from_sessionid((start, stop), node, root_id, session_id, 30)

    try:
        with nfstream_lock:
            stream = NFStreamer(
                str(pcap_file),
                decode_tunnels=True,
                bpf_filter=None,
                promiscuous_mode=True,
                snapshot_length=1536,
                idle_timeout=120,
                active_timeout=1800,
                accounting_mode=0,
                udps=None,
                n_dissections=20,
                statistical_analysis=False,
                splt_analysis=0,
                n_meters=0,
                performance_report=0,
            )
            # The pcap is read when iterating, so errors in the file show up here
            for flow in stream:
                # NFlow is not a dict and is not iterable; keys() returns its attribute names
                flow_keys = flow.keys()
                for key in flow_keys:
                    nfstream_result[key] = getattr(flow, key)
                # Should only be one flow so break
                break
    except Exception as exc:
        logger.error("NFStreamer failed for %s: %s", pcap_file, exc)
        raise HTTPException(status_code=404, detail="NFStreamer failed: " + str(exc)) from exc
    finally:
        pcap_file.unlink(missing_ok=True)

    logger.debug("NFStreamer returned %d fields for id=%s", len(nfstream_result), input_id)
    return nfstream_result


# Handle urls. The rootid handlers block, so they are plain functions that FastAPI runs in threads.


@app.get("/")
async def root():
    """Print default message."""
    return PrettyJSONResponse(
        {
            "message": "Get nfstream result for one rootid from Arkime.",
            "Basic json": "/rootid/<rootid>",
            "Prettyprint json": "/visual_rootid/<rootid>",
            "FastAPI": "/docs",
        }
    )


@app.get("/rootid/{input_id}")
def get_rootid(
    input_id: str,
    iso_start: str = "1970-01-01T00:00:00.000Z",
    iso_stop: str = "2100-12-31T23:59:59.000Z",
    node: str = "node",
):
    """Get parameters from Arkime and return nfstream results as raw json."""
    data = get_nfstream_info(input_id, iso_start, iso_stop, node)

    return json.loads(json.dumps(data))


@app.get("/visual_rootid/{input_id}")
def get_visual_rootid(
    input_id: str,
    iso_start: str = "1970-01-01T00:00:00.000Z",
    iso_stop: str = "2100-12-31T23:59:59.000Z",
    node: str = "default-arkime-node",
):
    """Get parameters from Arkime and return pretty printed nfstream results."""
    data = get_nfstream_info(input_id, iso_start, iso_stop, node)

    return PrettyJSONResponse(data)


@app.get("/docs", include_in_schema=False)
async def custom_swagger_ui_html():
    """Helper function for swagger."""
    return get_swagger_ui_html(
        openapi_url=app.openapi_url,
        title=app.title + " - Swagger UI",
        oauth2_redirect_url=app.swagger_ui_oauth2_redirect_url,
        swagger_js_url="/static/swagger-ui-bundle.js",
        swagger_css_url="/static/swagger-ui.css",
    )


@app.get(app.swagger_ui_oauth2_redirect_url, include_in_schema=False)
async def swagger_ui_redirect():
    """Helper function for swagger."""
    return get_swagger_ui_oauth2_redirect_html()


@app.get("/redoc", include_in_schema=False)
async def redoc_html():
    """Helper function for redoc."""
    return get_redoc_html(
        openapi_url=app.openapi_url,
        title=app.title + " - ReDoc",
        redoc_js_url="/static/redoc.standalone.js",
    )
