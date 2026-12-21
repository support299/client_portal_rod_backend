from rest_framework import serializers

from . import services
from .models import Resource


class ResourceSerializer(serializers.ModelSerializer):
    """A Resource Center item. Write: url (a Drive/Docs link shared as "Anyone with the link"),
    title (optional: defaults to the file's name in Drive), description, category, position,
    is_active.
    """

    title = serializers.CharField(max_length=200, required=False, allow_blank=True)
    file_type = serializers.SerializerMethodField()
    open_url = serializers.SerializerMethodField()
    preview_url = serializers.SerializerMethodField()
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = Resource
        fields = [
            "id",
            "title",
            "description",
            "category",
            "url",
            "kind",
            "file_name",
            "file_type",
            "open_url",
            "preview_url",
            "download_url",
            "position",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["kind", "file_name", "created_at", "updated_at"]

    def get_file_type(self, obj):
        return services.file_type_label(obj.kind, obj.file_name)

    def get_open_url(self, obj):
        return services.open_url(obj.kind, obj.drive_file_id)

    def get_preview_url(self, obj):
        return services.preview_url(obj.kind, obj.drive_file_id)

    def get_download_url(self, obj):
        return services.download_url(obj.kind, obj.drive_file_id)

    def validate_url(self, value):
        try:
            self._link = services.parse_drive_url(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))
        return value.strip()

    def validate_category(self, value):
        return value.strip()

    def validate(self, attrs):
        if "url" in attrs:
            kind, file_id = self._link
            same_file = self.instance and self.instance.drive_file_id == file_id
            # Only look the name up for a new file; editing other fields doesn't call Drive
            if same_file and self.instance.file_name:
                file_name = self.instance.file_name
            else:
                file_name = services.fetch_file_name(kind, file_id)
            attrs.update(kind=kind, drive_file_id=file_id, file_name=file_name)
        if "title" in attrs or not self.instance:
            title = attrs.get("title", "").strip()
            file_name = attrs.get("file_name", self.instance.file_name if self.instance else "")
            attrs["title"] = title or file_name or "Untitled resource"
        return attrs
