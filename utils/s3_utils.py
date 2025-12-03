import boto3
import uuid
import os

def upload_to_s3(file_path, bucket):
    s3 = boto3.client("s3")
    key = f"uploads/{uuid.uuid4()}.pdf"
    s3.upload_file(file_path, bucket, key)
    return key
