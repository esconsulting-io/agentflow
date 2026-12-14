"""Physical deletion must include revisions/multipart state and reject a partial S3 response."""

from uuid import UUID

import boto3
from botocore.stub import Stubber
import pytest

from framework.knowledge.storage_errors import S3PurgeIncomplete
from framework.services.s3_service import S3Service

KB_ID = str(UUID("11111111-1111-1111-1111-111111111111"))


@pytest.mark.parametrize("partial", [False, True])
async def test_purge_includes_versions_markers_and_aborted_multipart_and_verifies_empty(partial):
    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="fixture", aws_secret_access_key="fixture")
    service = S3Service("fixture")
    service.s3_client = client
    prefix = f"knowledge_bases/{KB_ID}/"
    scan = {"Bucket": service.bucket_name, "Prefix": prefix}
    upload = {"Bucket": service.bucket_name, "Key": prefix + "upload", "UploadId": "fixture-upload"}
    revisions = [
        {"Key": prefix + "original", "VersionId": "old"},
        {"Key": prefix + "original", "VersionId": "current"},
        {"Key": prefix + "removed", "VersionId": "marker"},
    ]
    with Stubber(client) as stub:
        stub.add_response(
            "list_multipart_uploads", {"Uploads": [{"Key": upload["Key"], "UploadId": upload["UploadId"]}]}, scan
        )
        stub.add_response("abort_multipart_upload", {}, upload)
        stub.add_client_error(
            "list_parts", service_error_code="NoSuchUpload", http_status_code=404, expected_params=upload
        )
        stub.add_response("list_object_versions", {"Versions": revisions[:2], "DeleteMarkers": revisions[2:]}, scan)
        stub.add_response(
            "delete_objects",
            {"Errors": [{"Key": revisions[0]["Key"], "Code": "AccessDenied"}]} if partial else {},
            {"Bucket": service.bucket_name, "Delete": {"Objects": revisions, "Quiet": True}},
        )
        if partial:
            with pytest.raises(S3PurgeIncomplete, match="object_revisions_retained"):
                await service.purge_kb_files(KB_ID)
        else:
            stub.add_response("list_objects_v2", {}, scan)
            stub.add_response("list_object_versions", {}, scan)
            stub.add_response("list_objects_v2", {}, scan)
            stub.add_response("list_multipart_uploads", {}, scan)
            await service.purge_kb_files(KB_ID)
        stub.assert_no_pending_responses()


async def test_exact_object_purge_removes_original_revisions_and_derivatives_but_preserves_live_neighbors():
    from framework.knowledge.sources.slide_asset_keys import ASSET_SUFFIX

    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="fixture", aws_secret_access_key="fixture")
    service = S3Service("fixture")
    service.s3_client = client
    prefix = f"knowledge_bases/{KB_ID}/"
    original, neighbor = prefix + "retired.pptx", prefix + "live.pptx"
    derivative = original + "." + "a" * 64 + ASSET_SUFFIX
    scan = {"Bucket": service.bucket_name, "Prefix": prefix}
    upload = {"Bucket": service.bucket_name, "Key": original, "UploadId": "retired-upload"}
    selected = [
        {"Key": original, "VersionId": "old"},
        {"Key": derivative, "VersionId": "asset"},
        {"Key": original, "VersionId": "marker"},
    ]
    unrelated = [{"Key": neighbor, "VersionId": "live"}, {"Key": original + ".unrelated.txt", "VersionId": "unrelated"}]
    with Stubber(client) as stub:
        stub.add_response(
            "list_multipart_uploads",
            {
                "Uploads": [
                    {"Key": original, "UploadId": upload["UploadId"]},
                    {"Key": neighbor, "UploadId": "live-upload"},
                ]
            },
            scan,
        )
        stub.add_response("abort_multipart_upload", {}, upload)
        stub.add_client_error(
            "list_parts", service_error_code="NoSuchUpload", http_status_code=404, expected_params=upload
        )
        stub.add_response(
            "list_object_versions", {"Versions": selected[:2] + unrelated, "DeleteMarkers": selected[2:]}, scan
        )
        stub.add_response(
            "delete_objects", {}, {"Bucket": service.bucket_name, "Delete": {"Objects": selected, "Quiet": True}}
        )
        stub.add_response("list_objects_v2", {"Contents": [{"Key": neighbor}]}, scan)
        stub.add_response("list_object_versions", {"Versions": unrelated}, scan)
        stub.add_response("list_objects_v2", {"Contents": [{"Key": neighbor}]}, scan)
        stub.add_response("list_multipart_uploads", {"Uploads": [{"Key": neighbor, "UploadId": "live-upload"}]}, scan)
        await service.purge_kb_object_keys(KB_ID, [original])
        stub.assert_no_pending_responses()
