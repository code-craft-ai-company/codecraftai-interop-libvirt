"""
    .. module:: volumesgroup
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Storage-volume API group for the libvirt client.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import os
import posixpath

from typing import List, Optional

from ccai.interop.libvirt.aspectslibvirt import (
    AspectsNative, DEFAULT_LIBVIRT_ASPECTS
)
from ccai.interop.libvirt.apigroups.retrysupport import run_with_retry
from ccai.interop.libvirt.connection.libvirtconnectionmanager import (
    LibvirtConnectionManager
)
from ccai.interop.libvirt.connection.virshparsers import (
    parse_key_value_block, parse_memory_kib, parse_volume_table,
    parse_xml_path_attribute
)
from ccai.interop.libvirt.exceptions.libvirtoperationerror import (
    LibvirtOperationError
)
from ccai.interop.libvirt.model.libvirtvolume import LibvirtVolume
from ccai.interop.libvirt.specs.libvirtvolumespec import (
    LibvirtVolumeSpec
)
from ccai.interop.libvirt.xml.storagepoolxmlcomposer import (
    StoragePoolXmlComposer
)


# Fallback path only: when the runner does NOT declare private_stdin
# (runner_capabilities), upload_volume stages its payload on the virsh host
# in base64 chunks of this many raw bytes.  Such a runner may carry stdin
# inside the remote command line (base64 again), so each chunk is kept well
# below Linux's 128 KiB per-argument limit.  A runner that declares
# private_stdin gets the whole payload in one call on standard input (raw
# bytes with binary_stdin, base64 text otherwise) and this size is unused.
UPLOAD_CHUNK_BYTES = 32 * 1024

# The staging scripts, run as ``sh -c <script> sh <staged-path>``.  The path
# is passed as "$1", never interpolated into the script.
UPLOAD_STAGE_RAW_SCRIPT = 'cat > "$1"'
UPLOAD_STAGE_BASE64_SCRIPT = 'base64 -d > "$1"'
UPLOAD_STAGE_CHUNK_SCRIPT = 'base64 -d >> "$1"'

# The volume formats upload_volume will write raw bytes into.  An empty
# format is what pools without a format concept (logical, disk) report.
UPLOAD_RAW_FORMATS = ("", "raw", "iso")

# mktemp template for the staged payload.  mktemp creates the file 0600
# with a random name, in $TMPDIR or /tmp on the virsh host.
UPLOAD_STAGING_TEMPLATE = "ccai-libvirt-upload.XXXXXXXXXX"


class VolumesGroup:
    """
        Storage-volume operations for :class:`LibvirtClient`.

        ``create_volume`` and ``delete_volume`` are idempotent.
        ``upload_volume`` writes bytes into a volume, creating a raw volume
        of the right capacity when it does not exist.
    """

    def __init__(self, *,
                 connection_manager: LibvirtConnectionManager) -> None:
        """
            Construct a VolumesGroup.

            :param connection_manager: The shared connection manager.
        """
        self._connection_manager: LibvirtConnectionManager = (
            connection_manager
        )
        self._composer: StoragePoolXmlComposer = StoragePoolXmlComposer()
        return

    def _require_pool(self, *, pool_name: str,
                      aspects: AspectsNative) -> None:
        """
            Verify a storage pool exists, raising when it is absent.

            :param pool_name: The pool name.
            :param aspects: The :class:`AspectsNative` carrier.

            :raises: :class:`LibvirtOperationError`
        """
        output = self._connection_manager.probe(
            args=["pool-info", pool_name], aspects=aspects)
        if output is None:
            err_msg_lines = ["The named storage pool was not found."]
            err_msg_lines.append("POOL: {}".format(pool_name))
            err_msg = os.linesep.join(err_msg_lines)
            raise LibvirtOperationError(err_msg)
        return

    def _find_volume_fields(self, *, pool_name: str, name: str,
                            aspects: AspectsNative) -> Optional[dict]:
        """
            Look up a volume's ``vol-info`` fields, tolerating absence.

            :param pool_name: The owning pool name.
            :param name: The volume name.
            :param aspects: The :class:`AspectsNative` carrier.

            :returns: The parsed field dict or ``None``.
        """
        output = self._connection_manager.probe(
            args=["vol-info", "--pool", pool_name, "--bytes", name],
            aspects=aspects)
        if output is None:
            rtnval = None
            return rtnval
        rtnval = parse_key_value_block(output)
        return rtnval

    def _volume_record(self, *, pool_name: str, name: str, fields: dict,
                       aspects: AspectsNative) -> LibvirtVolume:
        """
            Build a :class:`LibvirtVolume` from ``vol-info`` fields.

            :param pool_name: The owning pool name.
            :param name: The volume name.
            :param fields: The parsed ``vol-info`` field dict.
            :param aspects: The :class:`AspectsNative` carrier.

            :returns: A :class:`LibvirtVolume` record.
        """
        path_output = self._connection_manager.probe(
            args=["vol-path", "--pool", pool_name, name], aspects=aspects)
        path = path_output.strip() if path_output is not None else ""
        # vol-info does not report the format; read target/format@type
        # from the volume XML ("" when the document is unavailable).
        volume_format = ""
        xml_output = self._connection_manager.probe(
            args=["vol-dumpxml", "--pool", pool_name, name], aspects=aspects)
        if xml_output is not None:
            parsed_format = parse_xml_path_attribute(
                xml_output, path="target/format", attribute="type")
            if parsed_format is not None:
                volume_format = parsed_format
        rtnval = LibvirtVolume(
            name=name,
            pool_name=pool_name,
            path=path,
            capacity_bytes=parse_memory_kib(fields.get("Capacity", "0")),
            allocation_bytes=parse_memory_kib(fields.get("Allocation", "0")),
            volume_format=volume_format,
        )
        return rtnval

    def list_volumes(self, *, pool_name: str,
                     aspects: AspectsNative = DEFAULT_LIBVIRT_ASPECTS
                     ) -> List[LibvirtVolume]:
        """
            List all volumes in a storage pool.

            :param pool_name: The pool name.
            :param aspects: The :class:`AspectsNative` carrier.

            :returns: A list of :class:`LibvirtVolume` records.
        """
        manager = self._connection_manager

        def _operation() -> List[LibvirtVolume]:
            self._require_pool(pool_name=pool_name, aspects=aspects)
            output = manager.run(args=["vol-list", pool_name],
                                 aspects=aspects,
                                 description="list_volumes")
            records: List[LibvirtVolume] = []
            for row in parse_volume_table(output):
                fields = self._find_volume_fields(
                    pool_name=pool_name, name=row["name"], aspects=aspects)
                if fields is None:
                    continue
                records.append(self._volume_record(
                    pool_name=pool_name, name=row["name"], fields=fields,
                    aspects=aspects))
            return records

        rtnval = run_with_retry(operation=_operation, aspects=aspects,
                                description="list_volumes")
        return rtnval

    def create_volume(self, *, pool_name: str, spec: LibvirtVolumeSpec,
                      aspects: AspectsNative = DEFAULT_LIBVIRT_ASPECTS
                      ) -> LibvirtVolume:
        """
            Create a volume in a pool, idempotently.

            When a volume with the same name already exists the existing
            record is returned.

            :param pool_name: The pool name.
            :param spec: The :class:`LibvirtVolumeSpec`.
            :param aspects: The :class:`AspectsNative` carrier.

            :returns: A :class:`LibvirtVolume` record.
        """
        manager = self._connection_manager
        xml_document = self._composer.compose_volume(spec=spec)

        def _operation() -> LibvirtVolume:
            self._require_pool(pool_name=pool_name, aspects=aspects)
            existing = self._find_volume_fields(
                pool_name=pool_name, name=spec.name, aspects=aspects)
            if existing is not None:
                result = self._volume_record(
                    pool_name=pool_name, name=spec.name, fields=existing,
                    aspects=aspects)
                return result
            manager.run(args=["vol-create", pool_name, "/dev/stdin"],
                        stdin=xml_document, aspects=aspects,
                        description="create_volume")
            fields = self._find_volume_fields(
                pool_name=pool_name, name=spec.name, aspects=aspects)
            if fields is None:
                fields = {}
            result = self._volume_record(
                pool_name=pool_name, name=spec.name, fields=fields,
                aspects=aspects)
            return result

        rtnval = run_with_retry(operation=_operation, aspects=aspects,
                                description="create_volume")
        return rtnval

    def delete_volume(self, *, pool_name: str, name: str,
                      aspects: AspectsNative = DEFAULT_LIBVIRT_ASPECTS
                      ) -> None:
        """
            Delete a volume, idempotently.

            Deleting an unknown volume is a no-op.

            :param pool_name: The pool name.
            :param name: The volume name.
            :param aspects: The :class:`AspectsNative` carrier.

            :returns: ``None``.
        """
        manager = self._connection_manager

        def _operation() -> None:
            self._require_pool(pool_name=pool_name, aspects=aspects)
            existing = self._find_volume_fields(
                pool_name=pool_name, name=name, aspects=aspects)
            if existing is None:
                return None
            manager.run(args=["vol-delete", "--pool", pool_name, name],
                        aspects=aspects, description="delete_volume")
            return None

        run_with_retry(operation=_operation, aspects=aspects,
                       description="delete_volume")
        return

    def upload_volume(self, *, pool_name: str, name: str, content: bytes,
                      aspects: AspectsNative = DEFAULT_LIBVIRT_ASPECTS
                      ) -> LibvirtVolume:
        """
            Upload bytes into a storage volume (``virsh vol-upload``,
            virStorageVolUpload semantics), creating the volume first when
            it does not exist.

            * Volume absent: a ``raw`` volume of ``len(content)`` bytes is
              created, then the content is uploaded.
            * Volume present: the content is written over the start of the
              existing volume.  This is deliberate: the libvirt venue
              creates the seed volume with ``create_volume`` and then
              uploads into it (MYT-084).  The existing volume must be
              ``raw`` (or report no format) and at least ``len(content)``
              bytes, otherwise :class:`LibvirtOperationError` is raised
              and nothing is written.  Bytes past ``len(content)`` are left
              as they were; an ISO 9660 image is unaffected by them.

            Transport: ``virsh`` runs through the injected command runner.
            The content is staged in a private ``mktemp`` file (mode 0600,
            random name) on the host where ``virsh`` runs; ``virsh
            vol-upload`` streams that file to libvirt, the staged size is
            checked with ``wc -c`` first, and the file is removed in a
            ``finally`` block.  How the content reaches the file depends on
            what the runner declares (``runner_capabilities``):

            * ``private_stdin`` and ``binary_stdin``: the raw bytes go on
              standard input in one call, ``sh -c 'cat > "$1"'``.
            * ``private_stdin`` only: base64 text goes on standard input in
              one call and is decoded remotely, ``sh -c 'base64 -d > "$1"'``.
            * Neither (the fallback, unchanged from 1.4.0): base64 text in
              :data:`UPLOAD_CHUNK_BYTES` chunks, one runner call per chunk,
              ``sh -c 'base64 -d >> "$1"'``.  ``binary_stdin`` without
              ``private_stdin`` also takes this path.

            The content never appears in argv, a log line or an exception
            message.  The host needs a POSIX shell, ``mktemp``, ``cat``,
            ``base64``, ``wc`` and ``rm``, which every libvirt host has.
            These helpers are a documented exception to the virsh-only
            transport rule (D47).

            Exposure (fallback path only): a runner that does not declare
            ``private_stdin`` may carry stdin inside the remote command
            line, so chunks can briefly appear in the virsh host's process
            list, and a NoCloud seed may hold secrets (SSH keys, VPN auth
            keys).  With such a runner, running ``virsh`` through a local
            runner with a ``qemu+ssh://`` URI keeps the chunks off the
            hypervisor host; the bytes then reach it over the libvirt
            stream.  A runner that declares ``private_stdin`` promises the
            content stays on standard input, out of argv, process lists
            and logs.

            Each command is bounded by ``aspects.connection_timeout``; the
            whole operation (create, stage, upload, clean up) is retried on
            :class:`LibvirtConnectionError` within ``aspects.max_attempts``.

            :param pool_name: The pool name.
            :param name: The volume name.
            :param content: The bytes to upload; must not be empty.
            :param aspects: The :class:`AspectsNative` carrier.

            :returns: The :class:`LibvirtVolume` record of the volume.

            :raises: :class:`TypeError` when ``content`` is not bytes;
                :class:`ValueError` when it is empty;
                :class:`LibvirtOperationError` when the pool is missing,
                the existing volume is too small or not raw, the staged
                size does not match, the upload fails, or the staged file
                could not be removed after a successful upload;
                :class:`LibvirtConnectionError` when the host could not be
                reached.
        """
        if not isinstance(content, (bytes, bytearray, memoryview)):
            err_msg_lines = ["upload_volume content must be bytes."]
            err_msg_lines.append("TYPE: {}".format(type(content).__name__))
            err_msg = os.linesep.join(err_msg_lines)
            raise TypeError(err_msg)
        payload = bytes(content)
        if len(payload) == 0:
            err_msg_lines = ["upload_volume content must not be empty."]
            err_msg_lines.append("POOL: {}".format(pool_name))
            err_msg_lines.append("VOLUME: {}".format(name))
            err_msg = os.linesep.join(err_msg_lines)
            raise ValueError(err_msg)

        manager = self._connection_manager
        content_bytes = len(payload)
        volume_spec = LibvirtVolumeSpec(name=name,
                                        capacity_bytes=content_bytes,
                                        volume_format="raw")
        xml_document = self._composer.compose_volume(spec=volume_spec)

        def _operation() -> LibvirtVolume:
            self._require_pool(pool_name=pool_name, aspects=aspects)
            existing = self._find_volume_fields(
                pool_name=pool_name, name=name, aspects=aspects)
            if existing is None:
                manager.run(args=["vol-create", pool_name, "/dev/stdin"],
                            stdin=xml_document, aspects=aspects,
                            description="upload_volume")
            else:
                self._check_upload_target(
                    pool_name=pool_name, name=name, fields=existing,
                    content_bytes=content_bytes, aspects=aspects)

            self._stage_and_upload(pool_name=pool_name, name=name,
                                   payload=payload, aspects=aspects)

            fields = self._find_volume_fields(
                pool_name=pool_name, name=name, aspects=aspects)
            if fields is None:
                fields = {}
            result = self._volume_record(
                pool_name=pool_name, name=name, fields=fields,
                aspects=aspects)
            return result

        rtnval = run_with_retry(operation=_operation, aspects=aspects,
                                description="upload_volume")
        return rtnval

    def _check_upload_target(self, *, pool_name: str, name: str,
                             fields: dict, content_bytes: int,
                             aspects: AspectsNative) -> None:
        """
            Verify an existing volume can take an upload of
            ``content_bytes`` raw bytes.

            :param pool_name: The owning pool name.
            :param name: The volume name.
            :param fields: The volume's parsed ``vol-info`` fields.
            :param content_bytes: The payload size in bytes.
            :param aspects: The :class:`AspectsNative` carrier.

            :raises: :class:`LibvirtOperationError` when the volume is not
                raw or is smaller than the payload.
        """
        record = self._volume_record(pool_name=pool_name, name=name,
                                     fields=fields, aspects=aspects)
        if record.volume_format not in UPLOAD_RAW_FORMATS:
            err_msg_lines = ["The existing volume is not a raw volume; "
                             "upload_volume will not write raw bytes into "
                             "it."]
            err_msg_lines.append("POOL: {}".format(pool_name))
            err_msg_lines.append("VOLUME: {}".format(name))
            err_msg_lines.append("FORMAT: {}".format(record.volume_format))
            err_msg = os.linesep.join(err_msg_lines)
            raise LibvirtOperationError(err_msg)
        if record.capacity_bytes < content_bytes:
            err_msg_lines = ["The existing volume is smaller than the "
                             "content to upload."]
            err_msg_lines.append("POOL: {}".format(pool_name))
            err_msg_lines.append("VOLUME: {}".format(name))
            err_msg_lines.append("CAPACITY-BYTES: {}".format(
                record.capacity_bytes))
            err_msg_lines.append("CONTENT-BYTES: {}".format(content_bytes))
            err_msg_lines.append("Delete or resize the volume first.")
            err_msg = os.linesep.join(err_msg_lines)
            raise LibvirtOperationError(err_msg)
        return

    def _stage_and_upload(self, *, pool_name: str, name: str,
                          payload: bytes, aspects: AspectsNative) -> None:
        """
            Stage ``payload`` in a private temporary file on the virsh host,
            ``vol-upload`` it, and remove the file.

            The payload is written in one standard-input call when the
            runner declares ``private_stdin`` (raw bytes with
            ``binary_stdin``, base64 text otherwise), and in
            :data:`UPLOAD_CHUNK_BYTES` base64 chunks when it does not.

            :param pool_name: The owning pool name.
            :param name: The volume name.
            :param payload: The bytes to upload.
            :param aspects: The :class:`AspectsNative` carrier.

            :raises: :class:`LibvirtOperationError`,
                :class:`LibvirtConnectionError`
        """
        manager = self._connection_manager
        staged_output = manager.run_host(
            args=["mktemp", "-t", UPLOAD_STAGING_TEMPLATE],
            aspects=aspects, description="upload_volume (stage)")
        staged_path = staged_output.strip()
        if posixpath.isabs(staged_path) is False or \
                len(staged_path.splitlines()) != 1:
            err_msg_lines = ["mktemp on the virsh host did not return an "
                             "absolute path."]
            err_msg_lines.append("OUTPUT: {!r}".format(staged_path[:200]))
            err_msg = os.linesep.join(err_msg_lines)
            raise LibvirtOperationError(err_msg)

        uploaded = False
        try:
            self._write_staged_payload(staged_path=staged_path,
                                       payload=payload, aspects=aspects)

            size_output = manager.run_host(
                args=["wc", "-c", staged_path], aspects=aspects,
                description="upload_volume (verify)")
            size_fields = size_output.split()
            staged_bytes = -1
            if len(size_fields) > 0 and size_fields[0].isdigit():
                staged_bytes = int(size_fields[0])
            if staged_bytes != len(payload):
                err_msg_lines = ["The payload staged on the virsh host has "
                                 "the wrong size."]
                err_msg_lines.append("POOL: {}".format(pool_name))
                err_msg_lines.append("VOLUME: {}".format(name))
                err_msg_lines.append("EXPECTED-BYTES: {}".format(
                    len(payload)))
                err_msg_lines.append("STAGED-BYTES: {}".format(staged_bytes))
                err_msg = os.linesep.join(err_msg_lines)
                raise LibvirtOperationError(err_msg)

            manager.run(args=["vol-upload", "--pool", pool_name, name,
                              staged_path],
                        aspects=aspects, description="upload_volume")
            uploaded = True
        finally:
            removed = manager.try_host(args=["rm", "-f", staged_path],
                                       aspects=aspects)

        if uploaded is True and removed is False:
            err_msg_lines = ["The volume was uploaded, but the staged copy "
                             "of its content could not be removed from the "
                             "virsh host."]
            err_msg_lines.append("POOL: {}".format(pool_name))
            err_msg_lines.append("VOLUME: {}".format(name))
            err_msg_lines.append("STAGED-PATH: {}".format(staged_path))
            err_msg = os.linesep.join(err_msg_lines)
            raise LibvirtOperationError(err_msg)
        return

    def _write_staged_payload(self, *, staged_path: str, payload: bytes,
                              aspects: AspectsNative) -> None:
        """
            Write ``payload`` into the staged file on the virsh host.

            The runner's declared capabilities pick the path: one
            standard-input call when it declares ``private_stdin`` (raw
            bytes when it also declares ``binary_stdin``, base64 text
            otherwise); :data:`UPLOAD_CHUNK_BYTES` base64 chunks, one call
            each, when it does not.

            :param staged_path: The absolute path of the staged file.
            :param payload: The bytes to write.
            :param aspects: The :class:`AspectsNative` carrier.

            :raises: :class:`LibvirtOperationError`,
                :class:`LibvirtConnectionError`
        """
        manager = self._connection_manager
        capabilities = manager.runner_capabilities

        if capabilities.private_stdin is True:
            if capabilities.binary_stdin is True:
                manager.run_host(
                    args=["sh", "-c", UPLOAD_STAGE_RAW_SCRIPT, "sh",
                          staged_path],
                    stdin=payload, aspects=aspects,
                    description="upload_volume (stage)")
            else:
                encoded = base64.b64encode(payload).decode("ascii")
                manager.run_host(
                    args=["sh", "-c", UPLOAD_STAGE_BASE64_SCRIPT, "sh",
                          staged_path],
                    stdin=encoded + "\n", aspects=aspects,
                    description="upload_volume (stage)")
        else:
            offset = 0
            while offset < len(payload):
                chunk = payload[offset:offset + UPLOAD_CHUNK_BYTES]
                encoded = base64.b64encode(chunk).decode("ascii")
                manager.run_host(
                    args=["sh", "-c", UPLOAD_STAGE_CHUNK_SCRIPT, "sh",
                          staged_path],
                    stdin=encoded + "\n", aspects=aspects,
                    description="upload_volume (stage)")
                offset = offset + len(chunk)
        return

    def resize_volume(self, *, pool_name: str, name: str,
                      capacity_bytes: int,
                      aspects: AspectsNative = DEFAULT_LIBVIRT_ASPECTS
                      ) -> None:
        """
            Resize a volume to a new capacity.

            :param pool_name: The pool name.
            :param name: The volume name.
            :param capacity_bytes: The new capacity in bytes.
            :param aspects: The :class:`AspectsNative` carrier.

            :returns: ``None``.
        """
        manager = self._connection_manager

        def _operation() -> None:
            self._require_pool(pool_name=pool_name, aspects=aspects)
            manager.run(args=["vol-resize", "--pool", pool_name, name,
                              str(capacity_bytes)],
                        aspects=aspects, description="resize_volume")
            return None

        run_with_retry(operation=_operation, aspects=aspects,
                       description="resize_volume")
        return
