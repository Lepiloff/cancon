from unittest import mock

from django.core.files.base import ContentFile

from canna.custom_storages import MediaStorage, StaticStorage


def test_static_storage_uploads_css_gzipped():
    storage = StaticStorage(bucket_name='test-bucket')
    css = b'body{color:red}' * 1000

    with mock.patch.object(StaticStorage, 'bucket', new_callable=mock.PropertyMock) as bucket:
        uploaded = bucket.return_value.Object.return_value
        storage._save('css/test.css', ContentFile(css))

    extra_args = uploaded.upload_fileobj.call_args.kwargs['ExtraArgs']
    assert extra_args['ContentEncoding'] == 'gzip'
    assert extra_args['ContentType'] == 'text/css'


def test_media_storage_is_not_gzipped():
    assert MediaStorage(bucket_name='test-bucket').gzip is False
