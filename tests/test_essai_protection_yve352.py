"""PR d'essai YVE-352 : ce test échoue exprès, la PR ne doit pas pouvoir être fusionnée."""


def test_echec_volontaire_protection_de_main():
    assert 1 == 2, "échec volontaire (YVE-352), ne jamais fusionner"
