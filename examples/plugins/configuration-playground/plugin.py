"""Expose the active configuration and the package's configuration guide."""

from ouro.sdk.plugins import (
    Capabilities,
    Command,
    PluginContext,
    PluginRegistration,
    Result,
    Session,
    Skill,
)


def register(context: PluginContext) -> PluginRegistration:
    async def show(session: Session, argument: str) -> Result:
        return Result(str(context.config.get("label", "Example")), context.config_values())

    guide = Skill(
        "configuration-guide",
        "Inspect the active package configuration.",
        str(context.package_dir / "skills" / "configuration-guide" / "SKILL.md"),
    )
    return PluginRegistration(
        Capabilities(
            commands=(Command("show-config", "Show this package's settings.", show),),
            skills=(guide,),
        )
    )
