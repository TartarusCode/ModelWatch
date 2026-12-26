def is_latest_alias_model_id(model_id: str) -> bool:
    return model_id.startswith("~") or model_id.endswith("-latest")


def is_variant_model_id(model_id: str) -> bool:
    """True for routing/price variants (``:batch``, ``:tee``, ``:free``, ...).

    Variant IDs follow the same model but carry different routing, pricing or
    rate-limit characteristics. They are excluded from default lifecycle and
    price alerts so they do not multiply every base-model event.
    """
    return ":" in model_id
