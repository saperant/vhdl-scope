"""vhdl-scope: indexed RTL exploration."""
__version__ = "0.2.0"


def __getattr__(name: str):
    # the API is imported on first use, so that `vhdl-scope --help` stays fast
    if name == "Design":
        from .api import Design

        return Design
    raise AttributeError(name)
