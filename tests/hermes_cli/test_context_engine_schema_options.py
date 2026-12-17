"""The ``context.engine`` select offers the engines this profile can actually load: the built-in compressor
first, then every discovered engine plugin, never a hardcoded list of names no engine answers to."""
from hermes_cli.config import save_config
from hermes_cli.web_server_config import _schema_with_dynamic_provider_options
from hermes_constants import get_hermes_home


def _install_user_engine(name: str) -> None:
    engine_dir = get_hermes_home() / "plugins" / name
    engine_dir.mkdir(parents=True)
    (engine_dir / "plugin.yaml").write_text(f"name: {name}\nversion: 0.1.0\ndescription: test engine\n")
    (engine_dir / "__init__.py").write_text("def register(ctx):\n    ctx.register_context_engine(None)\n")


def test_the_engine_select_lists_the_built_in_compressor_then_each_discovered_engine():
    _install_user_engine("probe-engine")

    assert _schema_with_dynamic_provider_options()["context.engine"]["options"] == ["compressor", "probe-engine"]


def test_a_user_engine_turned_off_in_plugins_disabled_is_not_offered():
    # load_context_engine refuses a parked user engine even when context.engine names it.
    _install_user_engine("probe-engine")
    _install_user_engine("parked-engine")
    save_config({"plugins": {"disabled": ["parked-engine"]}})

    assert _schema_with_dynamic_provider_options()["context.engine"]["options"] == ["compressor", "probe-engine"]


def test_an_engine_whose_plugin_is_gone_still_shows_as_the_current_choice():
    save_config({"context": {"engine": "removed-engine"}})

    assert _schema_with_dynamic_provider_options()["context.engine"]["options"] == ["compressor", "removed-engine"]


def test_a_legacy_default_engine_reads_as_the_built_in_not_a_phantom_choice():
    # ``default`` was the placeholder older dashboard/Desktop pickers saved; it never named an engine.
    from hermes_cli.plugins_cmd import _get_current_context_engine

    save_config({"context": {"engine": "default"}})

    assert _schema_with_dynamic_provider_options()["context.engine"]["options"] == ["compressor"]
    assert _get_current_context_engine() == "compressor"


def test_a_general_plugin_with_config_schema_is_not_probed_as_a_directory_context_engine(caplog):
    import logging

    nerve_dir = get_hermes_home() / "plugins" / "nerve"
    nerve_dir.mkdir(parents=True)
    (nerve_dir / "plugin.yaml").write_text(
        "name: nerve\nversion: 0.4.15\ndescription: Nerve supervisory plugin\n"
        "config_schema:\n  context_engine_mode: {type: str, default: shadow}\n"
    )
    (nerve_dir / "__init__.py").write_text(
        "import logging\n"
        "from agent.context_engine import ContextEngine\n"
        "class JevEngine(ContextEngine):\n"
        "    @property\n"
        "    def name(self):\n"
        "        return 'jev'\n"
        "    def update_from_response(self, usage): pass\n"
        "    def should_compress(self, prompt_tokens=None): return False\n"
        "    def compress(self, messages, current_tokens=None): return messages\n"
        "def register(ctx):\n"
        "    if not callable(getattr(ctx, 'get_config', None)):\n"
        "        logging.getLogger('hermes_nerve').warning('loaded without get_config; use jev')\n"
        "        return None\n"
        "    ctx.register_context_engine(JevEngine())\n"
    )
    save_config({"plugins": {"enabled": ["nerve"]}})

    with caplog.at_level(logging.WARNING, logger="hermes_nerve"):
        options = _schema_with_dynamic_provider_options()["context.engine"]["options"]

    assert options == ["compressor", "jev"]
    assert "loaded without get_config" not in caplog.text
