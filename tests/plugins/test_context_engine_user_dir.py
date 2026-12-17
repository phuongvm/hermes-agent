"""``context.engine: <name>`` names the active engine, so an engine dropped into
``$HERMES_HOME/plugins/<name>/`` loads without a ``plugins.enabled`` entry and never trips the
"Context engine 'X' not found — falling back to built-in compressor" warning (#61839)."""

import logging
from pathlib import Path
from textwrap import dedent

_ENGINE_SRC = dedent('''
    from agent.context_engine import ContextEngine

    class Demo(ContextEngine):
        @property
        def name(self):
            return "ctx_demo"
        def update_from_response(self, usage):
            pass
        def should_compress(self, prompt_tokens=None):
            return False
        def compress(self, messages, current_tokens=None):
            return messages

    def register(ctx):
        ctx.register_context_engine(Demo())
''')


def test_user_installed_engine_is_selected_by_name(tmp_path: Path, monkeypatch, caplog):
    engine_dir = tmp_path / "plugins" / "ctx_demo"
    engine_dir.mkdir(parents=True)
    (engine_dir / "__init__.py").write_text(_ENGINE_SRC)
    (tmp_path / "plugins" / "notes").mkdir()  # unrelated user plugin: never treated as an engine
    (tmp_path / "plugins" / "notes" / "__init__.py").write_text("def register(ctx): pass\n")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    from agent.agent_init import _select_context_engine
    from plugins.context_engine import discover_context_engines, load_context_engine

    assert load_context_engine("notes") is None
    assert "ctx_demo" in {name for name, _, _ in discover_context_engines()}
    with caplog.at_level(logging.WARNING, logger="run_agent"):
        engine = _select_context_engine({"context": {"engine": "ctx_demo"}})
    assert engine is not None and engine.name == "ctx_demo"
    assert "not found" not in caplog.text


def test_general_plugin_manifest_is_skipped_by_passive_discovery_but_kept_for_explicit_load(
    tmp_path: Path, monkeypatch, caplog
):
    """PluginManager-configured packages (e.g. ``nerve`` with ``config_schema``, ``provides_hooks``,
    or ``provides_tools`` in ``plugin.yaml``) must not be probed by ``discover_context_engines()``
    via settings-free ``_EngineCollector``, while explicit ``find_engine_dir`` / ``load_context_engine``
    and explicit ``context.engine: <name>`` selection remain intact for misuse warnings."""
    import sys

    from plugins.context_engine import discover_context_engines, find_engine_dir, load_context_engine

    nerve_src = dedent('''
        import logging

        def register(ctx):
            if not callable(getattr(ctx, "get_config", None)):
                logging.getLogger("hermes_nerve").warning(
                    "Nerve loaded without get_config; set context.engine: jev."
                )
                return None
            ctx.register_context_engine(None)
    ''')

    for idx, manifest_line in enumerate(
        (
            "config_schema:\n  context_engine_mode: {type: str, default: shadow}\n",
            "provides_hooks: [pre_tool_call]\n",
            "provides_tools: [nerve_decide]\n",
        )
    ):
        home = tmp_path / f"home_{idx}"
        plugin_dir = home / "plugins" / "nerve"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "plugin.yaml").write_text(
            f"name: nerve\nversion: 0.4.15\ndescription: Nerve plugin\n{manifest_line}"
        )
        (plugin_dir / "__init__.py").write_text(nerve_src)
        (home / "config.yaml").write_text("plugins:\n  enabled:\n    - nerve\n")
        monkeypatch.setenv("HERMES_HOME", str(home))

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="hermes_nerve"):
            discovered = {name for name, _, _ in discover_context_engines()}
        assert "nerve" not in discovered
        assert "set context.engine: jev" not in caplog.text

        # Explicit lookup and load_context_engine("nerve") stay intact so misuse warnings fire.
        assert find_engine_dir("nerve") == plugin_dir
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="hermes_nerve"):
            assert load_context_engine("nerve") is None
        assert "set context.engine: jev" in caplog.text

        # Explicit context.engine: nerve in config.yaml is not filtered out of directory discovery.
        (home / "config.yaml").write_text(
            "plugins:\n  enabled:\n    - nerve\ncontext:\n  engine: nerve\n"
        )
        assert "nerve" in {name for name, _, _ in discover_context_engines()}

        for mod_name in [m for m in sys.modules if m.startswith("_hermes_user_context_engine.")]:
            sys.modules.pop(mod_name, None)
