def msg(text: str, **kw) -> str:
    """Human-readable message with {placeholders} filled in."""
    return text.format(**kw) if kw else text
