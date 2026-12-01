from importlib.resources import files


def test_oai_chart_values_are_packaged():
    package = files("r2lab_experiments")
    assert package.joinpath("assets/ran/oai/values.yaml.j2").is_file()


def test_ocudu_chart_values_are_packaged():
    package = files("r2lab_experiments")
    assert package.joinpath("assets/ran/ocudu/values.yaml.j2").is_file()
