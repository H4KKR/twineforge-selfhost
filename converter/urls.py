from django.urls import path

from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("guide/", views.guide, name="guide"),
    path("upload/", views.upload, name="upload"),
    path("signing-key/", views.signing_key, name="signing_key"),
    path("signing-key/download/", views.download_keystore, name="download_keystore"),
    path("job/<uuid:job_id>/", views.job_detail, name="job_detail"),
    path("job/<uuid:job_id>/status/", views.job_status, name="job_status"),
    path("job/<uuid:job_id>/delete/", views.delete_job, name="delete_job"),
    path("job/<uuid:job_id>/download/<str:kind>/", views.download_build, name="download_build"),
    path("api/build/", views.trigger_build, name="api_build"),
]
