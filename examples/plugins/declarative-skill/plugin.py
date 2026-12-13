from ouro.sdk.plugins import Capabilities, PluginContext, PluginRegistration, Skill


def register(context: PluginContext) -> PluginRegistration:
    directory = context.package_dir / "skills" / "daily-review"
    skill = Skill("daily-review", "Turn an activity log into a daily review.", str(directory))
    return PluginRegistration(Capabilities(skills=(skill,)))
