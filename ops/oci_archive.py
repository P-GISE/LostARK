"""Read-only OCI graph validation for Docker save archives on containerd."""
import gzip
import hashlib
import json
import re
import tarfile

OCI_INDEX = 'application/vnd.oci.image.index.v1+json'
OCI_MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
OCI_CONFIG = 'application/vnd.oci.image.config.v1+json'
OCI_LAYER = 'application/vnd.oci.image.layer.v1.tar'
PROVENANCE = 'https://slsa.dev/provenance/v1'


def _check(condition, reason):
    if not condition:
        raise ValueError(reason)


def _json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            _check(key not in result, 'duplicate_json_key')
            result[key] = value
        return result
    def constant(_value):
        _check(False, 'invalid_json_constant')
    return json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_constant=constant)


def _digest(value):
    _check(type(value) is str and re.fullmatch('sha256:[0-9a-f]{64}', value), 'invalid_oci_digest')
    return 'blobs/sha256/' + value.removeprefix('sha256:')


def _tar_metadata(source, wanted, *, hash_blobs=False):
    source.seek(0)
    files, metadata = {}, {}
    entries = total = metadata_bytes = 0
    with gzip.GzipFile(fileobj=source, mode='rb') as expanded:
        while True:
            header = expanded.read(512)
            _check(len(header) == 512, 'truncated_image_tar')
            if header == bytes(512):
                _check(expanded.read(512) == bytes(512), 'invalid_tar_end')
                trailing = expanded.read(1024**2 + 1)
                _check(len(trailing) <= 1024**2 and not trailing.strip(b'\x00'), 'invalid_tar_trailer')
                break
            member = tarfile.TarInfo.frombuf(header, 'utf-8', 'strict')
            entries += 1
            _check(entries <= 4096 and member.name not in files, 'duplicate_or_excess_tar_entries')
            _check(member.type in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE), 'unsupported_tar_entry')
            if member.isdir():
                _check(member.name in ('blobs', 'blobs/sha256') and member.size == 0, 'invalid_tar_directory')
            else:
                _check(member.name in ('index.json', 'manifest.json', 'oci-layout', 'repositories')
                        or re.fullmatch('blobs/sha256/[0-9a-f]{64}', member.name), 'invalid_tar_path')
            _check(type(member.size) is int and 0 <= member.size <= 4 * 1024**3, 'invalid_tar_entry_size')
            total += member.size
            _check(total <= 4 * 1024**3, 'image_tar_expansion_limit')
            files[member.name] = (member.size, member.isfile())
            collect = member.name in wanted
            if collect or member.name in ('index.json', 'manifest.json', 'oci-layout', 'repositories'):
                _check(member.isfile() and member.size <= 1024**2, 'oci_json_size')
            blob = hashlib.sha256() if hash_blobs and member.name.startswith('blobs/sha256/') else None
            remaining = member.size
            chunks = []
            while remaining:
                chunk = expanded.read(min(remaining, 1024**2))
                _check(bool(chunk), 'truncated_tar_entry')
                remaining -= len(chunk)
                if blob is not None:
                    blob.update(chunk)
                if collect:
                    chunks.append(chunk)
            if blob is not None:
                _check(member.name == 'blobs/sha256/' + blob.hexdigest(), 'layer_digest_mismatch')
            padding = (-member.size) % 512
            if padding:
                raw_padding = expanded.read(padding)
                _check(len(raw_padding) == padding and not raw_padding.strip(b'\x00'), 'invalid_tar_padding')
            if collect:
                metadata_bytes += member.size
                _check(metadata_bytes <= 8 * 1024**2, 'oci_metadata_limit')
                metadata[member.name] = b''.join(chunks)
    _check(set(metadata) == wanted, 'missing_oci_metadata')
    return files, metadata


def _descriptors(source, files, rows, budget):
    wanted = {_digest(row['digest']) for row in rows}
    listing, raw = _tar_metadata(source, wanted)
    _check(listing == files, 'image_tar_headers_changed')
    budget -= sum(map(len, raw.values()))
    _check(budget >= 0, 'oci_metadata_limit')
    values = []
    for row in rows:
        body = raw[_digest(row['digest'])]
        _check(type(row['size']) is int and row['size'] == len(body)
                and 'sha256:' + hashlib.sha256(body).hexdigest() == row['digest'], 'descriptor_size_or_digest')
        values.append(_json(body))
    return values, wanted, budget


def _attested_image(source, files, index, revision, budget):
    """Bind the one linux/amd64 image to its BuildKit provenance statement."""
    _check(index['schemaVersion'] == 2 and index['mediaType'] == OCI_INDEX
            and len(index['manifests']) == 2, 'exact_nested_index')
    image, proof = index['manifests']
    _check(image['mediaType'] == proof['mediaType'] == OCI_MANIFEST
            and image['platform'] == {'os': 'linux', 'architecture': 'amd64'}
            and proof['platform'] == {'os': 'unknown', 'architecture': 'unknown'}
            and proof['annotations'] == {'vnd.docker.reference.type': 'attestation-manifest',
                                         'vnd.docker.reference.digest': image['digest']}, 'proof_and_platform')
    (manifest, attestation), requested, budget = _descriptors(source, files, [image, proof], budget)
    _check(attestation['schemaVersion'] == 2 and attestation['mediaType'] == OCI_MANIFEST
            and attestation['config']['mediaType'] == OCI_CONFIG
            and len(attestation['layers']) == 1, 'attestation_shape')
    layer = attestation['layers'][0]
    _check(layer['mediaType'] == 'application/vnd.in-toto+json'
            and layer['annotations']['in-toto.io/predicate-type'] == PROVENANCE, 'proof_layer')
    (config, statement), proof_paths, _ = _descriptors(source, files, [attestation['config'], layer], budget)
    _check(config == {'os': 'unknown', 'architecture': 'unknown', 'config': {},
                       'rootfs': {'type': 'layers', 'diff_ids': [layer['digest']]}}, 'attestation_config')
    _check(statement['predicateType'] == PROVENANCE and statement['subject'] == [
        {'name': 'pkg:docker/lostark-party-app@' + revision + '?platform=linux%2Famd64',
         'digest': {'sha256': image['digest'][7:]}}], 'proof_subject')
    return manifest, requested | proof_paths


def verify_archive(source, revision, ci_id, config_id):
    """Return the top-level image ID only after validating both OCI and Docker metadata."""
    _check(type(revision) is str and re.fullmatch('[0-9a-f]{40}', revision), 'exact_runtime_revision')
    _digest(ci_id)
    config_path = _digest(config_id)
    files, first = _tar_metadata(source, {'index.json', 'manifest.json', 'oci-layout'}, hash_blobs=True)
    layout = _json(first['oci-layout'])
    _check(layout == {'imageLayoutVersion': '1.0.0'}, 'unsupported_oci_layout')
    index = _json(first['index.json'])
    _check(type(index) is dict and index.get('schemaVersion') == 2
            and index.get('mediaType') == OCI_INDEX
            and type(index.get('manifests')) is list and len(index['manifests']) == 1, 'single_oci_manifest_required')
    descriptor = index['manifests'][0]
    _check(type(descriptor) is dict and descriptor.get('mediaType') in (OCI_MANIFEST, OCI_INDEX),
            'oci_manifest_descriptor')
    manifest_id = descriptor.get('digest')
    manifest_path = _digest(manifest_id)
    _check(type(descriptor.get('annotations')) is dict
            and descriptor['annotations'].get('io.containerd.image.name')
            == 'docker.io/library/lostark-party-app:' + revision
            and descriptor['annotations'].get('org.opencontainers.image.ref.name') == revision,
            'oci_revision_annotations')
    if 'platform' in descriptor:
        _check(type(descriptor['platform']) is dict
                and descriptor['platform'].get('os') == 'linux'
                and descriptor['platform'].get('architecture') == 'amd64'
                and descriptor['platform'].get('variant', '') == '', 'oci_descriptor_platform')
    second_files, second = _tar_metadata(source, {manifest_path, config_path})
    _check(files == second_files, 'image_tar_headers_changed')
    _check(sum(map(len, first.values())) + sum(map(len, second.values())) <= 8 * 1024**2,
            'oci_metadata_limit')
    manifest_raw, config_raw = second[manifest_path], second[config_path]
    _check(type(descriptor.get('size')) is int and descriptor['size'] == len(manifest_raw)
            and 'sha256:' + hashlib.sha256(manifest_raw).hexdigest() == manifest_id, 'oci_manifest_digest_size')
    manifest = _json(manifest_raw)
    requested = set()
    if descriptor['mediaType'] == OCI_INDEX:
        _check(ci_id == manifest_id, 'ci_index_mismatch')
        budget = 8 * 1024**2 - sum(map(len, first.values())) - sum(map(len, second.values()))
        manifest, requested = _attested_image(source, files, manifest, revision, budget)
    _check(type(manifest) is dict and manifest.get('schemaVersion') == 2
            and manifest.get('mediaType') == OCI_MANIFEST, 'oci_manifest_schema')
    config_descriptor = manifest.get('config')
    _check(type(config_descriptor) is dict and config_descriptor.get('mediaType') == OCI_CONFIG
            and config_descriptor.get('digest') == config_id and type(config_descriptor.get('size')) is int
            and config_descriptor['size'] == len(config_raw)
            and 'sha256:' + hashlib.sha256(config_raw).hexdigest() == config_id, 'oci_config_digest_size')
    config = _json(config_raw)
    _check(type(config) is dict and config.get('os') == 'linux' and config.get('architecture') == 'amd64'
            and config.get('variant', '') == '' and type(config.get('config')) is dict
            and type(config['config'].get('Labels')) is dict
            and config['config']['Labels'].get('org.opencontainers.image.revision') == revision,
            'oci_config_platform_revision')
    layers = manifest.get('layers')
    _check(type(layers) is list and 1 <= len(layers) <= 4096, 'oci_layers_shape')
    layer_paths = []
    for layer in layers:
        _check(type(layer) is dict and layer.get('mediaType') in (OCI_LAYER, OCI_LAYER + '+gzip')
                and type(layer.get('size')) is int and 0 < layer['size'] <= 4 * 1024**3, 'oci_layer_descriptor')
        layer_path = _digest(layer.get('digest'))
        _check(files.get(layer_path) == (layer['size'], True), 'oci_layer_file_size')
        layer_paths.append(layer_path)
    _check({k for k in files if k.startswith('blobs/sha256/')} == set(layer_paths) | requested | {manifest_path,config_path},
            'complete_graph_membership')
    legacy = _json(first['manifest.json'])
    _check(type(legacy) is list and len(legacy) == 1 and type(legacy[0]) is dict
            and legacy[0].get('RepoTags') == ['lostark-party-app:' + revision]
            and legacy[0].get('Config') == config_path and legacy[0].get('Layers') == layer_paths,
            'legacy_oci_graph_mismatch')
    _check(ci_id in (config_id, manifest_id), 'unproven_ci_image_identity')
    return manifest_id
