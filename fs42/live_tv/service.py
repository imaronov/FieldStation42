"""Headless service entry point using the existing Uvicorn dependency."""

import argparse
import logging

from .app import create_app
from .discovery import DEFAULT_RUNTIME, DiscoveryError, EndpointOwner
from .recovery import ScheduleBuildRequests


def load_settings():
    # Only load the main configuration, not StationManager (which also checks
    # graphical guide channels). Reuse the existing validated Live TV defaults.
    from fs42.station_io import StationIO

    io = StationIO()
    conf = io.load_main_config()
    if conf is None:
        conf = {}
    if not isinstance(conf, dict):
        raise ValueError("Main configuration must be an object.")
    return io.resolve_live_tv_config(conf.get("live_tv", {}))


def serve_asgi(app, listener):
    import uvicorn

    # The service owns a prebound 127.0.0.1 ephemeral socket; do not use the
    # configured public host/port, environment proxy headers, or extra workers.
    config = uvicorn.Config(app, host="127.0.0.1", port=0, workers=1, interface="asgi3",
                            lifespan="on", proxy_headers=False, access_log=False,
                            server_header=False, timeout_keep_alive=5,
                            timeout_graceful_shutdown=5, limit_concurrency=64,
                            ws_max_size=64 * 1024)
    server = uvicorn.Server(config)
    server.run(sockets=[listener])
    if not server.started:
        raise RuntimeError("Live TV ASGI server did not start.")


def run_backend(settings, runtime_dir=DEFAULT_RUNTIME, serve=serve_asgi):
    """No listener, discovery or process activity when explicitly disabled."""
    if settings.get("enabled") is not True:
        logging.getLogger("LiveTV").info("Live TV is disabled; not starting the backend.")
        return False
    with EndpointOwner(runtime_dir) as owner, ScheduleBuildRequests() as requests:
        serve(create_app(owner, request_build=requests.request_build), owner.listener)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description="FieldStation42 private Live TV backend (headless)")
    parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s:%(name)s:%(message)s")
    try:
        run_backend(load_settings())
    except DiscoveryError as exc:
        logging.getLogger("LiveTV").error("%s", exc)
        return 1
    except (OSError, ValueError, ImportError, RuntimeError):
        # Avoid printing configuration, endpoint secrets or request data.
        logging.getLogger("LiveTV").error("Live TV startup failed; check main configuration, runtime permissions and installed requirements.")
        return 1
    return 0
