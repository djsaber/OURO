import logging

from ouro.sdk.plugins import Data, Hook, PluginContext, PluginRegistration, Session


async def observe(session: Session, event: Data) -> None:
    logging.getLogger(__name__).info(
        "Run %s in session %s finished with status %s",
        event["run_id"],
        session.session_id,
        event["status"],
    )


def register(context: PluginContext) -> PluginRegistration:
    return PluginRegistration(hooks=(Hook("on_run_finished", observe),))
