def main() -> None:
    from app.core.app_logging import setup_app_logging

    logger = setup_app_logging()
    logger.info("Application entrypoint starting.")
    from app.gui.pyqt_app import run

    try:
        run()
    except Exception:
        logger.exception("Unhandled exception in GUI runtime.")
        raise


if __name__ == "__main__":
    main()
