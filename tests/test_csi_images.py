from dataclasses import dataclass, replace
from types import SimpleNamespace

from r2lab_experiments import (
    DURANTA_IMAGES_AW2S_REPOSITORY,
    DURANTA_IMAGES_BUILDS,
    DURANTA_IMAGES_FHI72_REPOSITORY,
    DURANTA_IMAGES_REPOSITORY,
    duranta_images_tag,
    name_oai_fhi72_csi_images,
    oai_image_tag,
)


@dataclass(frozen=True)
class Image:
    repository: str
    image_tag: str

    def model_copy(self, update):
        return replace(self, **update)


def _ran(image):
    du = SimpleNamespace(implementation="oai", type="du", image=image)
    return SimpleNamespace(deployment_model=SimpleNamespace(ran=SimpleNamespace(components={"du01": du})))


def _config():
    return SimpleNamespace(metrics=SimpleNamespace(csi=SimpleNamespace(components=[])))


def test_duranta_images_tag_gets_the_ghcr_image():
    tag, commit = next(iter(DURANTA_IMAGES_BUILDS.items()))
    ran = _ran(Image("docker.io/oaisoftwarealliance/oai-gnb-fhi72", tag))
    assert name_oai_fhi72_csi_images(ran, _config()) == ["du01"]
    assert ran.deployment_model.ran.components["du01"].image == Image(DURANTA_IMAGES_REPOSITORY, f"{tag}-sha-{commit}")


def test_other_tag_keeps_the_r2lab_ci_image():
    ran = _ran(Image("docker.io/oaisoftwarealliance/oai-gnb-fhi72", "2026.w46"))
    assert name_oai_fhi72_csi_images(ran, _config()) == ["du01"]
    assert ran.deployment_model.ran.components["du01"].image == Image(
        "docker.io/r2labuser/oai-gnb-fhi72-csi", "2026.w46"
    )


def test_csi_image_is_kept():
    image = Image("docker.io/r2labuser/oai-gnb-fhi72-csi", "2026.w46")
    ran = _ran(image)
    assert name_oai_fhi72_csi_images(ran, _config()) == []
    assert ran.deployment_model.ran.components["du01"].image == image


def test_duranta_images_fhi72_gets_the_csi_image_of_the_same_build():
    tag = duranta_images_tag(next(iter(DURANTA_IMAGES_BUILDS)))
    ran = _ran(Image(DURANTA_IMAGES_FHI72_REPOSITORY, tag))
    assert name_oai_fhi72_csi_images(ran, _config()) == ["du01"]
    assert ran.deployment_model.ran.components["du01"].image == Image(DURANTA_IMAGES_REPOSITORY, tag)


def test_duranta_images_tag_and_oai_image_tag():
    oai_tag, commit = next(iter(DURANTA_IMAGES_BUILDS.items()))
    assert duranta_images_tag(oai_tag) == f"{oai_tag}-sha-{commit}"
    assert oai_image_tag(DURANTA_IMAGES_FHI72_REPOSITORY, oai_tag) == duranta_images_tag(oai_tag)
    assert oai_image_tag("docker.io/oaisoftwarealliance/oai-gnb", oai_tag) == oai_tag
    assert oai_image_tag(DURANTA_IMAGES_AW2S_REPOSITORY, oai_tag) == duranta_images_tag(oai_tag)
    aw2s_without_csi = DURANTA_IMAGES_AW2S_REPOSITORY.removesuffix("-csi")
    assert oai_image_tag(aw2s_without_csi, oai_tag) == duranta_images_tag(oai_tag)
