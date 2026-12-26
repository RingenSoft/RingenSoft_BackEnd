"""La grilla debe servir a barcos reales: zonas cerca de cada puerto y nunca en tierra."""
import pytest

from services.fish_grid import PUERTOS_PERU, cruza_tierra, get_puerto, zonas_alcanzables


@pytest.mark.parametrize("puerto", PUERTOS_PERU, ids=lambda p: p["id"])
def test_cada_puerto_tiene_zonas_cercanas(puerto):
    zonas = zonas_alcanzables(puerto, 60)
    assert zonas, "sin zonas a menos de 60 km"


def test_detecta_tramos_por_tierra():
    pisco, lima_este = get_puerto("PISCO"), {"lat": -12.0, "lon": -76.0}
    assert cruza_tierra(pisco, lima_este)
    assert not cruza_tierra(get_puerto("CALLAO"), {"lat": -12.0, "lon": -78.0})


def test_id_antiguo_de_camana():
    assert get_puerto("CAMANÃ") is get_puerto("CAMANA")
