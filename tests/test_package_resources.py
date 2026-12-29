from importlib.resources import files

import jinja2
from ansible.plugins.filter.core import FilterModule


def test_oai_chart_values_are_packaged():
    package = files("r2lab_experiments")
    assert package.joinpath("assets/ran/oai/values.yaml.j2").is_file()


def test_ocudu_chart_values_are_packaged():
    package = files("r2lab_experiments")
    assert package.joinpath("assets/ran/ocudu/values.yaml.j2").is_file()


def test_ocudu_values_route_the_n3xx_management_address():
    environment = jinja2.Environment(  # noqa: S701 - YAML, not HTML
        loader=jinja2.DictLoader(
            {
                "values": files("r2lab_experiments").joinpath("assets/ran/ocudu/values.yaml.j2").read_text(),
                "ran/ocudu/ocudu-gnb/values.yaml.j2": '      hostInterface: "r2lab_usrp"\n      type: macvlan\n',
            }
        ),
        trim_blocks=True,
    )
    environment.filters["regex_replace"] = FilterModule().filters()["regex_replace"]

    def render(radio):
        return environment.get_template("values").render(
            component={"type": "gnb", "derived_radio_config": {"radio": radio}}
        )

    assert '"r2lab_usrp"\n      routes: [{"dst": "192.168.3.0/24"}]\n      type: macvlan\n' in render("n3xx")
    assert "routes:" not in render("")
