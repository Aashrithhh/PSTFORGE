"""PSTforge — parse Microsoft Purview .pst archives to structured JSON."""

__version__ = "0.1.0"

from pstforge.config import PSTForgeConfig, load_config

__all__ = ["PSTForgeConfig", "__version__", "load_config"]


def run_pipeline(config: "PSTForgeConfig"):  # type: ignore[no-untyped-def]
    """Run the full two-pass pipeline. Imported lazily to keep `import pstforge` light."""
    from pstforge.pipeline import run_pipeline as _run

    return _run(config)
