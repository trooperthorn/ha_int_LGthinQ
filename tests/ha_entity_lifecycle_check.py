"""Run in CI with real Home Assistant: every entity class takes entity_id changes in place.

Since core 2026.11 an entity_id change is applied in place, except for custom
integration classes that define async_added_to_hass, async_will_remove_from_hass
or async_prepare_to_add_to_hass without async_entity_id_changed: core removes
and re-adds those, a fallback it drops in 2027.11. This asks core's own
predicate about every entity class the integration defines.
"""
import importlib
import inspect
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from homeassistant.helpers import entity as ha_entity

PACKAGE = "custom_components.lg_thinq_extended"


def main() -> None:
    requires_readd = getattr(ha_entity, "_entity_class_requires_readd", None)
    if requires_readd is None:
        print("Core no longer removes and re-adds entities on an entity_id change; nothing to check")
        return
    root = Path(__file__).resolve().parents[1] / "custom_components" / "lg_thinq_extended"
    classes = set()
    for path in root.glob("*.py"):
        module = importlib.import_module(f"{PACKAGE}.{path.stem}")
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, ha_entity.Entity) and cls.__module__.startswith(PACKAGE):
                classes.add(cls)
    assert classes
    readd = sorted(f"{cls.__module__}.{cls.__qualname__}" for cls in classes if requires_readd(cls))
    assert not readd, f"removed and re-added on an entity_id change: {readd}"
    print(f"{len(classes)} entity classes take entity_id changes in place")


main()
