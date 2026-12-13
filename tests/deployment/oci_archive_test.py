"""Synthetic containerd archives for the same verifier installed on S1."""
import gzip
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import unittest

spec = importlib.util.spec_from_file_location("oci_archive", Path(__file__).parents[2] / "ops/oci_archive.py")
oci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oci)

REV = "b" * 40
TAG = "lostark-party-app:" + REV


def archive(nested=True, issue=None):
    files = {}

    def blob(data, media):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        files[oci._digest(digest)] = raw
        return {"digest": digest, "size": len(raw), "mediaType": media}

    layer = blob(gzip.compress(b"layer") if nested else b"layer", oci.OCI_LAYER + ("+gzip" if nested else ""))
    config = blob({"os": "linux", "architecture": "amd64", "config": {
        "Labels": {"org.opencontainers.image.revision": REV}}}, oci.OCI_CONFIG)
    app = blob({"schemaVersion": 2, "mediaType": oci.OCI_MANIFEST, "config": config,
                "layers": [layer]}, oci.OCI_MANIFEST)
    app["platform"] = {"os": "linux", "architecture": "amd64"}
    top = app
    if nested:
        subject = "0" * 64 if issue == "wrong subject" else app["digest"][7:]
        proof = blob({"predicateType": oci.PROVENANCE, "subject": [{
            "name": "pkg:docker/lostark-party-app@" + REV + "?platform=linux%2Famd64",
            "digest": {"sha256": subject}}]}, "application/vnd.in-toto+json")
        proof["annotations"] = {"in-toto.io/predicate-type": oci.PROVENANCE}
        att_config = blob({"os": "unknown", "architecture": "unknown", "config": {},
                           "rootfs": {"type": "layers", "diff_ids": [proof["digest"]]}}, oci.OCI_CONFIG)
        att = blob({"schemaVersion": 2, "mediaType": oci.OCI_MANIFEST, "config": att_config,
                    "layers": [proof]}, oci.OCI_MANIFEST)
        att["annotations"] = {"vnd.docker.reference.type": "attestation-manifest",
                              "vnd.docker.reference.digest": app["digest"]}
        att["platform"] = {"os": "unknown", "architecture": "unknown"}
        if issue == "wrong platform":
            app["platform"]["architecture"] = "arm64"
        if issue == "wrong size":
            att["size"] += 1
        top = blob({"schemaVersion": 2, "mediaType": oci.OCI_INDEX,
                    "manifests": [app, app if issue == "two apps" else att]}, oci.OCI_INDEX)
    top["annotations"] = {"io.containerd.image.name": "docker.io/library/" + TAG,
                          "org.opencontainers.image.ref.name": REV}
    files["index.json"] = json.dumps({"schemaVersion": 2, "mediaType": oci.OCI_INDEX, "manifests": [top]}).encode()
    files["oci-layout"] = b'{"imageLayoutVersion":"1.0.0"}'
    files["manifest.json"] = json.dumps([{"RepoTags": [TAG], "Config": oci._digest(config["digest"]),
                                         "Layers": [oci._digest(layer["digest"])]}]).encode()
    if issue == "modified layer":
        path = oci._digest(layer["digest"])
        files[path] = b"!" + files[path][1:]
    if issue == "extra blob":
        blob(b"unexpected", oci.OCI_LAYER)
    source = io.BytesIO()
    with tarfile.open(fileobj=source, mode="w:gz") as tar:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return source, top["digest"], config["digest"]


class ReleaseArchiveTests(unittest.TestCase):
    def test_direct_and_attested_image_ids(self):
        for nested in (False, True):
            source, image, config = archive(nested)
            self.assertEqual(oci.verify_archive(source, REV, image, config), image)
            if not nested:
                self.assertEqual(oci.verify_archive(source, REV, config, config), image)

    def test_rejects_invalid_graphs(self):
        for issue in ("wrong subject", "two apps", "modified layer", "wrong size", "wrong platform", "extra blob"):
            with self.subTest(issue=issue):
                source, image, config = archive(issue=issue)
                with self.assertRaises(ValueError):
                    oci.verify_archive(source, REV, image, config)

    def test_rejects_mismatched_release_coordinates(self):
        source, image, config = archive()
        for args in [("a" * 40, image, config), (REV, config, config), (REV, image, image)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                oci.verify_archive(source, *args)
