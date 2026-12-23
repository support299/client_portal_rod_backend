from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers

from accounts.models import User
from accounts.serializers import UserSerializer, password_status
from ghl.models import GHLContact
from ghl.services import CustomFieldService

from .draw_services import DrawService
from .models import (
    DocumentRequest, DocumentType, DrawRequest, DrawRequestStatusChange, ExceptionRecipient, Loan,
    LoanAccessRequest, LoanDocument, LoanException, LoanNote, StaffTask, SyncIssue,
)
from .services import DocumentService, LoanService


class LoanOfficerSerializer(UserSerializer):
    # The officer who is the opportunity's assigned user in GHL (listed first, highlight it).
    is_ghl_assignee = serializers.BooleanField(read_only=True, default=False)
    # Null when the officer has no GHL user, so they can't be made the main officer.
    ghl_user_id = serializers.CharField(source="ghl_user.user_id", read_only=True, default=None)

    class Meta(UserSerializer.Meta):
        fields = UserSerializer.Meta.fields + ["is_ghl_assignee", "ghl_user_id"]


class StaffBorrowerSerializer(UserSerializer):
    """The borrower as staff see them: also whether they have set a password yet (if not, staff can
    email them the set-password link, see LoanInviteBorrowerView) and password_status, the alert
    for a contact who was never invited (see password_status in accounts.serializers)."""

    has_password = serializers.SerializerMethodField()
    password_status = serializers.SerializerMethodField()

    class Meta(UserSerializer.Meta):
        fields = UserSerializer.Meta.fields + ["has_password", "password_status"]

    def get_has_password(self, obj):
        return obj.has_usable_password()

    def get_password_status(self, obj):
        return password_status(obj)


class LoanSerializer(serializers.ModelSerializer):
    # Read through the opportunity: GHL is the source of truth for these.
    name = serializers.CharField(source="opportunity.name", read_only=True)
    loan_amount = serializers.DecimalField(source="opportunity.monetary_value", max_digits=14, decimal_places=2, read_only=True)
    contact = serializers.CharField(source="opportunity.contact_id", read_only=True)
    location_id = serializers.CharField(source="opportunity.location_id", read_only=True)
    pipeline_id = serializers.CharField(source="opportunity.pipeline_id", read_only=True)
    pipeline_name = serializers.CharField(source="opportunity.stage.pipeline_name", read_only=True, allow_null=True)
    pipeline_stage_id = serializers.CharField(source="opportunity.pipeline_stage_id", read_only=True)
    stage_name = serializers.CharField(source="opportunity.stage.name", read_only=True, allow_null=True)
    opportunity_status = serializers.CharField(source="opportunity.status", read_only=True)
    source = serializers.CharField(source="opportunity.source", read_only=True)
    assigned_to = serializers.CharField(source="opportunity.assigned_to", read_only=True)
    lost_reason_id = serializers.CharField(source="opportunity.lost_reason_id", read_only=True)
    expected_close_date = serializers.DateField(source="opportunity.expected_close_date", read_only=True)
    custom_fields = serializers.JSONField(source="opportunity.custom_fields", read_only=True)
    # When the deal was created in GHL; the loan list is sorted by it, newest first.
    opportunity_created_at = serializers.DateTimeField(source="opportunity.date_added", read_only=True)
    borrower = StaffBorrowerSerializer(read_only=True)
    loan_officers = LoanOfficerSerializer(many=True, read_only=True)  # GHL assignee first
    loan_officer = LoanOfficerSerializer(read_only=True)  # first officer, for single-officer clients
    # The status is the opportunity's stage in the loan pipeline: the id is the stable key, the name the label.
    status = serializers.CharField(source="opportunity.pipeline_stage_id", read_only=True)
    status_label = serializers.CharField(source="opportunity.stage.name", read_only=True, allow_null=True)
    # True when the viewer may only look (granted read-only access): the UI hides its write controls.
    # Read from visible_loans' can_write annotation, so the list costs no extra queries.
    read_only = serializers.SerializerMethodField()

    class Meta:
        model = Loan
        fields = [
            "id", "loan_number", "opportunity", "contact", "borrower", "loan_officers", "loan_officer", "status",
            "status_label", "name", "loan_amount", "location_id", "pipeline_id", "pipeline_name",
            "pipeline_stage_id", "stage_name", "opportunity_status", "source", "assigned_to",
            "lost_reason_id", "expected_close_date", "custom_fields", "opportunity_created_at", "holdback_amount",
            "created_by", "created_at", "updated_at", "read_only",
        ]
        read_only_fields = fields

    def get_read_only(self, obj):
        from .views import loan_write_allowed  # views imports this module

        request = self.context.get("request")
        return bool(request) and not loan_write_allowed(request.user, obj)


class LoanContactSerializer(serializers.ModelSerializer):
    """The GHL contact on a loan's opportunity, for the staff loan page."""

    website = serializers.CharField(source="raw.website", read_only=True, default="")
    timezone = serializers.CharField(source="raw.timezone", read_only=True, default="")

    class Meta:
        model = GHLContact
        fields = [
            "ghl_id", "contact_name", "first_name", "last_name", "email", "phone", "company_name",
            "website", "type", "source", "tags", "address1", "city", "state", "postal_code", "country",
            "timezone", "dnd", "date_added", "date_updated",
        ]
        read_only_fields = fields


class LoanDetailSerializer(LoanSerializer):
    """One loan for the staff loan page: LoanSerializer plus the GHL contact, more opportunity
    dates and named custom fields. Forecast/probability fields are left out on purpose.
    """

    custom_fields = serializers.SerializerMethodField()
    contact_details = serializers.SerializerMethodField()
    original_close_date = serializers.DateField(source="opportunity.original_close_date", read_only=True)
    last_stage_change_at = serializers.DateTimeField(source="opportunity.last_stage_change_at", read_only=True)
    last_status_change_at = serializers.DateTimeField(source="opportunity.last_status_change_at", read_only=True)
    opportunity_updated_at = serializers.DateTimeField(source="opportunity.date_updated", read_only=True)
    synced_at = serializers.DateTimeField(source="opportunity.synced_at", read_only=True)

    class Meta(LoanSerializer.Meta):
        fields = LoanSerializer.Meta.fields + [
            "contact_details", "original_close_date", "last_stage_change_at", "last_status_change_at",
            "opportunity_updated_at", "synced_at",
        ]
        read_only_fields = fields

    def _field_names(self, obj):
        return CustomFieldService.names(obj.opportunity.location_id)

    def get_custom_fields(self, obj):
        return CustomFieldService.labelled(obj.opportunity.custom_fields, self._field_names(obj))

    def get_contact_details(self, obj):
        contact = obj.opportunity.contact
        if contact is None:
            return None
        data = LoanContactSerializer(contact).data
        data["custom_fields"] = CustomFieldService.labelled(contact.custom_fields, self._field_names(obj))
        return data


class LoanOfficerContactSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(source="get_full_name", read_only=True)

    class Meta:
        model = User
        fields = ["full_name", "email", "phone"]


class BorrowerLoanSerializer(serializers.ModelSerializer):
    """What a borrower sees of their own loan: no internal CRM/pipeline fields."""

    loan_officers = LoanOfficerContactSerializer(many=True, read_only=True)
    loan_officer = LoanOfficerContactSerializer(read_only=True)
    status = serializers.CharField(source="opportunity.pipeline_stage_id", read_only=True)
    status_label = serializers.CharField(source="opportunity.stage.name", read_only=True, allow_null=True)
    name = serializers.CharField(source="opportunity.name", read_only=True)
    loan_amount = serializers.DecimalField(source="opportunity.monetary_value", max_digits=14, decimal_places=2, read_only=True)
    expected_close_date = serializers.DateField(source="opportunity.expected_close_date", read_only=True)

    class Meta:
        model = Loan
        fields = [
            "id", "loan_number", "name", "loan_amount", "status", "status_label", "expected_close_date",
            "holdback_amount", "loan_officers", "loan_officer", "created_at", "updated_at",
        ]
        read_only_fields = fields


class BrokerLoanSerializer(BorrowerLoanSerializer):
    """What a broker sees of a client's loan: the borrower view plus who the client is."""

    borrower = UserSerializer(read_only=True)

    class Meta(BorrowerLoanSerializer.Meta):
        fields = BorrowerLoanSerializer.Meta.fields + ["borrower"]
        read_only_fields = fields


class LoanUpdateSerializer(serializers.ModelSerializer):
    """Editable loan fields. The officers may only be changed by admins (enforced in validate).

    loan_officers and holdback_amount are saved on the loan; name, loan_amount, expected_close_date and
    main_officer (as assigned_to) belong to the opportunity and are pushed to GHL by the view
    (see LoanDetailView).
    """

    name = serializers.CharField(max_length=255, required=False)
    loan_amount = serializers.DecimalField(max_digits=14, decimal_places=2, required=False)
    expected_close_date = serializers.DateField(required=False, allow_null=True)
    loan_officers = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.exclude(role=User.Role.BORROWER), many=True, required=False,
    )
    # Single-officer shorthand: same as loan_officers=[id] (or [] for null).
    loan_officer = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.exclude(role=User.Role.BORROWER), allow_null=True, required=False, write_only=True,
    )
    # The main officer: joins the team and becomes the opportunity's assigned user in GHL.
    main_officer = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.exclude(role=User.Role.BORROWER).select_related("ghl_user"),
        required=False, write_only=True,
    )

    class Meta:
        model = Loan
        fields = [
            "name", "loan_amount", "expected_close_date", "holdback_amount", "loan_officers", "loan_officer",
            "main_officer",
        ]

    def validate_loan_amount(self, value):
        if value < 0:
            raise serializers.ValidationError("Loan amount can't be negative.")
        return value

    def validate_holdback_amount(self, value):
        if value is None:
            if self.instance.draws.filter(is_deleted=False).exists():
                raise serializers.ValidationError("This loan has draws, so its holdback can't be removed.")
            return value
        if value < 0:
            raise serializers.ValidationError("Holdback can't be negative.")
        committed = self.instance.draw_summary()
        committed = committed["redeemed"] + committed["in_progress"]
        if value < committed:
            raise serializers.ValidationError(
                f"Draws already take ${committed:,.2f} of this loan, so the holdback can't be less."
            )
        return value

    def validate(self, attrs):
        user = self.context["request"].user
        if "loan_officer" in attrs:
            if "loan_officers" in attrs:
                raise serializers.ValidationError("Send loan_officers or loan_officer, not both.")
            single = attrs.pop("loan_officer")
            attrs["loan_officers"] = [single] if single else []
        if "loan_officers" in attrs and not user.is_app_admin:
            current = {u.pk for u in self.instance.loan_officers}
            if {u.pk for u in attrs["loan_officers"]} != current:
                raise serializers.ValidationError({"loan_officers": "Only admins can reassign a loan."})
        main = attrs.get("main_officer")
        if main is not None:
            if not user.is_app_admin and main.pk != self.instance.ghl_assignee_id:
                raise serializers.ValidationError({"main_officer": "Only admins can reassign a loan."})
            ghl_user = getattr(main, "ghl_user", None)
            if ghl_user is None or ghl_user.deleted:
                raise serializers.ValidationError(
                    {"main_officer": f"{main.email} has no GHL user, so they can't be assigned in GHL."}
                )
            if "loan_officers" in attrs and main not in attrs["loan_officers"]:
                attrs["loan_officers"].append(main)
        # The holdback is part of the loan, so it can't exceed the loan amount. Check the
        # values after this update: either may be changed here, or both.
        if "holdback_amount" in attrs or "loan_amount" in attrs:
            holdback = attrs.get("holdback_amount", self.instance.holdback_amount)
            loan_amount = attrs.get("loan_amount", self.instance.opportunity.monetary_value)
            if holdback is not None and loan_amount is not None and holdback > loan_amount:
                field = "holdback_amount" if "holdback_amount" in attrs else "loan_amount"
                raise serializers.ValidationError(
                    {field: f"The holdback (${holdback:,.2f}) can't be more than the loan amount (${loan_amount:,.2f})."}
                )
        return attrs

    def to_representation(self, instance):
        # The loan page replaces its loan with this response, so send the full detail
        return LoanDetailSerializer(instance, context=self.context).data


def validate_upload(file):
    if file.size > DocumentService.MAX_UPLOAD_SIZE:
        raise serializers.ValidationError(
            f"Files can be at most {DocumentService.MAX_UPLOAD_SIZE // (1024 * 1024)} MB."
        )
    return file


def validate_same_loan(serializer, doc_request):
    if doc_request is not None and doc_request.loan_id != serializer.context["loan"].pk:
        raise serializers.ValidationError("That request belongs to another loan.")
    return doc_request


class DocumentUserSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(source="get_full_name", read_only=True)

    class Meta:
        model = User
        fields = ["id", "full_name"]


class DocumentTypeSerializer(serializers.ModelSerializer):
    """A document type. template_file (multipart, fill_form types only) replaces the blank form."""

    has_template = serializers.SerializerMethodField()
    template_file = serializers.FileField(write_only=True, required=False, validators=[validate_upload])

    class Meta:
        model = DocumentType
        fields = [
            "id", "name", "category", "kind", "description", "is_default", "position", "is_active",
            "template_name", "has_template", "template_file",
        ]
        read_only_fields = ["template_name"]

    def get_has_template(self, obj):
        return bool(obj.template_ghl_media_id)

    def validate(self, attrs):
        kind = attrs.get("kind") or getattr(self.instance, "kind", DocumentType.Kind.UPLOAD)
        if "template_file" in attrs and kind != DocumentType.Kind.FILL_FORM:
            raise serializers.ValidationError({"template_file": "Only fill_form types have a blank form."})
        return attrs


class LoanDocumentSerializer(serializers.ModelSerializer):
    """A file's metadata. The GHL url is left out on purpose (files are public there): use download_url."""

    document_type_name = serializers.CharField(source="document_type.name", read_only=True, default=None)
    uploaded_by = DocumentUserSerializer(read_only=True)
    reviewed_by = DocumentUserSerializer(read_only=True)
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = LoanDocument
        fields = [
            "id", "loan", "request", "draw", "document_type", "document_type_name", "direction",
            "visible_to_borrower", "origin", "review_status", "reviewed_by", "reviewed_at",
            "name", "content_type", "size", "uploaded_by", "uploaded_at", "download_url",
        ]
        read_only_fields = fields

    def get_download_url(self, obj):
        # A shared blank form has no loan; it is downloaded through the loan whose request shares it.
        loan_id = obj.loan_id or self.context.get("loan_id")
        if loan_id is None:
            return None
        return reverse("loan:loan_document_download", kwargs={"loan_pk": loan_id, "pk": obj.pk})


class LoanDocumentUploadSerializer(serializers.Serializer):
    """POST body (multipart) for a new file.

    direction and visible_to_borrower are staff-only: borrower files are always borrower
    uploads, visible to them. Staff files default to a lender share, or a borrower upload when
    sent against a request (uploading on the borrower's behalf).
    """

    file = serializers.FileField(validators=[validate_upload])
    request = serializers.PrimaryKeyRelatedField(
        queryset=DocumentRequest.objects.filter(is_deleted=False), required=False, allow_null=True,
    )
    # A draw's photos, invoices, lien waivers or inspection report.
    draw = serializers.PrimaryKeyRelatedField(
        queryset=DrawRequest.objects.filter(is_deleted=False), required=False, allow_null=True,
    )
    document_type = serializers.PrimaryKeyRelatedField(
        queryset=DocumentType.objects.filter(is_active=True), required=False, allow_null=True,
    )
    direction = serializers.ChoiceField(choices=LoanDocument.Direction.choices, required=False)
    visible_to_borrower = serializers.BooleanField(required=False, default=True)

    def validate_request(self, value):
        return validate_same_loan(self, value)

    def validate_draw(self, value):
        if value is not None and value.loan_id != self.context["loan"].pk:
            raise serializers.ValidationError("That draw belongs to another loan.")
        return value

    def validate(self, attrs):
        user = self.context["request"].user
        if user.is_portal_user:
            attrs["direction"] = LoanDocument.Direction.BORROWER_UPLOAD
            attrs["visible_to_borrower"] = True
        elif "direction" not in attrs:
            attrs["direction"] = (
                LoanDocument.Direction.BORROWER_UPLOAD if attrs.get("request")
                else LoanDocument.Direction.LENDER_SHARE
            )
        return attrs


class LoanDocumentUpdateSerializer(serializers.ModelSerializer):
    """Staff edits to a file. A new review_status records the reviewer and moves the file's
    request along (see DocumentService.review); reviewer_note is saved on that request.
    """

    request = serializers.PrimaryKeyRelatedField(
        queryset=DocumentRequest.objects.filter(is_deleted=False), required=False, allow_null=True,
    )
    reviewer_note = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = LoanDocument
        fields = ["name", "request", "document_type", "visible_to_borrower", "review_status", "reviewer_note"]

    def validate_request(self, value):
        return validate_same_loan(self, value)

    def update(self, instance, validated_data):
        review_status = validated_data.pop("review_status", None)
        note = validated_data.pop("reviewer_note", None)
        instance = super().update(instance, validated_data)
        if review_status is not None and (review_status != instance.review_status or note is not None):
            DocumentService.review(instance, review_status, self.context["request"].user, note)
        return instance

    def to_representation(self, instance):
        return LoanDocumentSerializer(instance, context=self.context).data


class DocumentRequestSerializer(serializers.ModelSerializer):
    """A document request with its files. Expects documents prefetched into active_documents."""

    document_type_name = serializers.CharField(source="document_type.name", read_only=True, default=None)
    requested_by = DocumentUserSerializer(read_only=True)
    reviewed_by = DocumentUserSerializer(read_only=True)
    form_document = serializers.SerializerMethodField()
    documents = serializers.SerializerMethodField()

    class Meta:
        model = DocumentRequest
        fields = [
            "id", "loan", "document_type", "document_type_name", "name", "description", "kind",
            "form_document", "source", "message", "status", "reviewer_note", "requested_by",
            "requested_at", "due_date", "reviewed_by", "reviewed_at", "updated_at", "documents",
        ]
        read_only_fields = fields

    def get_form_document(self, obj):
        if obj.form_document is None or obj.form_document.is_deleted:
            return None
        return LoanDocumentSerializer(obj.form_document, context={**self.context, "loan_id": obj.loan_id}).data

    def get_documents(self, obj):
        return LoanDocumentSerializer(obj.active_documents, many=True, context=self.context).data


class DocumentRequestCreateSerializer(serializers.Serializer):
    """POST body for a new request: a document_type (name, description and kind default to its
    own), or a name. form_file (multipart, fill_form only) shares this loan's own blank form
    instead of the type's template.
    """

    document_type = serializers.PrimaryKeyRelatedField(
        queryset=DocumentType.objects.filter(is_active=True), required=False, allow_null=True,
    )
    name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    description = serializers.CharField(required=False, allow_blank=True)
    kind = serializers.ChoiceField(choices=DocumentType.Kind.choices, required=False)
    due_date = serializers.DateField(required=False, allow_null=True)
    form_file = serializers.FileField(required=False, validators=[validate_upload])

    def validate(self, attrs):
        document_type = attrs.get("document_type")
        if not attrs.get("name"):
            if document_type is None:
                raise serializers.ValidationError({"name": "Send a name or a document_type."})
            attrs["name"] = document_type.name
        if "description" not in attrs and document_type is not None:
            attrs["description"] = document_type.description
        attrs.setdefault("kind", document_type.kind if document_type else DocumentType.Kind.UPLOAD)
        if "form_file" in attrs and attrs["kind"] != DocumentType.Kind.FILL_FORM:
            raise serializers.ValidationError({"form_file": "Only fill_form requests share a form."})
        return attrs


class DocumentRequestUpdateSerializer(serializers.ModelSerializer):
    """Staff edits to a request; the view records the reviewer when the status is decided."""

    class Meta:
        model = DocumentRequest
        fields = ["name", "description", "due_date", "status", "reviewer_note"]

    def to_representation(self, instance):
        return DocumentRequestSerializer(instance, context=self.context).data


class DrawStatusChangeSerializer(serializers.ModelSerializer):
    changed_by = DocumentUserSerializer(read_only=True)

    class Meta:
        model = DrawRequestStatusChange
        fields = ["id", "from_status", "to_status", "amount_approved", "changed_by", "changed_at", "note"]
        read_only_fields = fields


class DrawRequestSerializer(serializers.ModelSerializer):
    """A draw with its files and status history. Expects files prefetched into active_files.

    allowed_statuses lists what the requesting user may move it to (see DrawService).
    """

    submitted_by = DocumentUserSerializer(read_only=True)
    files = serializers.SerializerMethodField()
    status_changes = DrawStatusChangeSerializer(many=True, read_only=True)
    allowed_statuses = serializers.SerializerMethodField()

    class Meta:
        model = DrawRequest
        fields = [
            "id", "loan", "number", "status", "amount_requested", "amount_approved", "borrower_comment",
            "staff_note", "submitted_by", "submitted_at", "message", "updated_at", "allowed_statuses", "files", "status_changes",
        ]
        read_only_fields = fields

    def get_files(self, obj):
        return LoanDocumentSerializer(obj.active_files, many=True, context=self.context).data

    def get_allowed_statuses(self, obj):
        return DrawService.allowed_transitions(obj, self.context["request"].user)


class DrawRequestCreateSerializer(serializers.Serializer):
    """POST body for a new draw; files are uploaded afterwards to the loan's documents with draw=<id>."""

    amount_requested = serializers.DecimalField(max_digits=14, decimal_places=2)
    borrower_comment = serializers.CharField(required=False, allow_blank=True, default="")


class DrawRequestUpdateSerializer(serializers.ModelSerializer):
    """Edits to a draw's details; status changes go through DrawStatusSerializer.

    Borrowers may only change amount_requested and borrower_comment, and only while the draw
    is submitted or needs info. Staff may change everything here.
    """

    BORROWER_FIELDS = {"amount_requested", "borrower_comment"}

    class Meta:
        model = DrawRequest
        fields = ["amount_requested", "amount_approved", "borrower_comment", "staff_note"]

    def validate(self, attrs):
        user = self.context["request"].user
        if user.is_portal_user:
            if set(attrs) - self.BORROWER_FIELDS:
                raise serializers.ValidationError("You can only change the amount and your comment.")
            if self.instance.status not in DrawService.BORROWER_EDITABLE:
                raise serializers.ValidationError("This draw is being reviewed and can't be changed now.")
        return attrs

    def update(self, instance, validated_data):
        return DrawService.update(instance, **validated_data)

    def to_representation(self, instance):
        return DrawRequestSerializer(instance, context=self.context).data


class DrawStatusSerializer(serializers.Serializer):
    """POST body to move a draw: status, and optionally a note (the reason, logged and posted in
    chat) and amount_approved (staff, needed to approve).
    """

    status = serializers.ChoiceField(choices=DrawRequest.Status.choices)
    note = serializers.CharField(required=False, allow_blank=True, default="")
    amount_approved = serializers.DecimalField(max_digits=14, decimal_places=2, required=False)

    def validate(self, attrs):
        user = self.context["request"].user
        if user.is_portal_user and "amount_approved" in attrs:
            raise serializers.ValidationError("Only staff can set the approved amount.")
        return attrs


class LoanNoteSerializer(serializers.ModelSerializer):
    """An internal loan note. can_edit: the requesting user wrote it or is an admin."""

    author = DocumentUserSerializer(read_only=True)
    can_edit = serializers.SerializerMethodField()

    class Meta:
        model = LoanNote
        fields = ["id", "loan", "body", "is_pinned", "author", "created_at", "updated_at", "can_edit"]
        read_only_fields = ["id", "loan", "author", "created_at", "updated_at", "can_edit"]

    def validate_body(self, value):
        if not value.strip():
            raise serializers.ValidationError("A note can't be empty.")
        return value

    def get_can_edit(self, obj):
        user = self.context["request"].user
        return user.is_app_admin or obj.author_id == user.pk


class ExceptionRecipientSerializer(serializers.ModelSerializer):
    """A saved email address that is emailed about loan exceptions."""

    class Meta:
        model = ExceptionRecipient
        fields = ["id", "name", "email"]

    def to_internal_value(self, data):
        # Lowercased before the unique check, so Rod@x.com and rod@x.com are one address
        if isinstance(data.get("email"), str):
            data = {**data, "email": data["email"].strip().lower()}
        return super().to_internal_value(data)


class LoanExceptionSerializer(serializers.ModelSerializer):
    """An exception requested on a loan. The loan_* fields identify the deal on the Exceptions tab.
    can_edit: the requesting user wrote it or is an admin."""

    author = DocumentUserSerializer(read_only=True)
    loan_name = serializers.SerializerMethodField()
    loan_number = serializers.CharField(source="loan.loan_number", read_only=True, default=None)
    can_edit = serializers.SerializerMethodField()

    class Meta:
        model = LoanException
        fields = [
            "id", "loan", "loan_name", "loan_number", "body", "status",
            "author", "created_at", "updated_at", "can_edit",
        ]
        read_only_fields = ["id", "loan", "loan_name", "loan_number", "author", "created_at", "updated_at"]

    def validate_body(self, value):
        if not value.strip():
            raise serializers.ValidationError("An exception can't be empty.")
        return value

    def get_loan_name(self, obj):
        return str(obj.loan)

    def get_can_edit(self, obj):
        user = self.context["request"].user
        return user.is_app_admin or obj.author_id == user.pk


class SyncIssueSerializer(serializers.ModelSerializer):
    """A sync problem for the Sync issues tab. opportunity_name is the GHL opportunity's name, when synced."""

    kind_label = serializers.CharField(source="get_kind_display", read_only=True)
    opportunity_name = serializers.SerializerMethodField()
    loan_number = serializers.CharField(source="loan.loan_number", read_only=True, default=None)
    # For an open broker email conflict with a borrower login: who "Make broker" would promote.
    promotable_user = serializers.SerializerMethodField()
    # For an open broker mismatch: the broker "Switch broker" would replace, and the one from GHL.
    broker_switch = serializers.SerializerMethodField()

    class Meta:
        model = SyncIssue
        fields = [
            "id", "kind", "kind_label", "opportunity_id", "opportunity_name", "loan", "loan_number",
            "message", "resolved_at", "created_at", "updated_at", "promotable_user", "broker_switch",
        ]
        read_only_fields = fields

    def get_opportunity_name(self, obj):
        opportunity = self.context.get("opportunities", {}).get(obj.opportunity_id)
        return opportunity.name if opportunity else ""

    def get_promotable_user(self, obj):
        opportunity = self.context.get("opportunities", {}).get(obj.opportunity_id)
        if opportunity is None or obj.resolved_at or obj.kind != SyncIssue.Kind.BROKER_EMAIL_CONFLICT:
            return None
        email = LoanService.broker_email(opportunity)
        if not email:
            return None
        user = User.objects.filter(
            email__iexact=email, role=User.Role.BORROWER,
        ).select_related("broker").first()
        if user is None:
            return None
        return {
            "id": user.pk,
            "name": user.get_full_name().strip() or user.email,
            "broker_name": (user.broker.get_full_name().strip() or user.broker.email) if user.broker else None,
        }

    def get_broker_switch(self, obj):
        opportunity = self.context.get("opportunities", {}).get(obj.opportunity_id)
        if opportunity is None or obj.resolved_at or obj.kind != SyncIssue.Kind.BROKER_MISMATCH or obj.loan is None:
            return None
        email = LoanService.broker_email(opportunity)
        borrower = obj.loan.borrower
        current = borrower.broker
        if not email or current is None:
            return None
        return {
            "borrower": borrower.get_full_name().strip() or borrower.email,
            "current_broker": current.get_full_name().strip() or current.email,
            "new_broker_email": email,
        }


class StaffTaskSerializer(serializers.ModelSerializer):
    """A manual staff to-do. Write assigned_to_id to (re)assign; completed true/false marks it
    done or reopens it (completed_at/completed_by follow automatically)."""

    loan = serializers.PrimaryKeyRelatedField(
        queryset=Loan.objects.filter(is_deleted=False), required=False, allow_null=True,
    )
    loan_name = serializers.SerializerMethodField()
    assigned_to = DocumentUserSerializer(read_only=True)
    assigned_to_id = serializers.PrimaryKeyRelatedField(
        source="assigned_to", write_only=True,
        queryset=User.objects.filter(is_active=True).exclude(role__in=(User.Role.BORROWER, User.Role.BROKER)),
    )
    created_by = DocumentUserSerializer(read_only=True)
    completed_by = DocumentUserSerializer(read_only=True)
    completed = serializers.BooleanField(write_only=True, required=False)

    class Meta:
        model = StaffTask
        fields = [
            "id", "title", "note", "loan", "loan_name", "assigned_to", "assigned_to_id",
            "due_date", "completed", "completed_at", "completed_by", "created_by", "created_at",
        ]
        read_only_fields = ["completed_at", "completed_by", "created_by", "created_at"]

    def get_loan_name(self, obj):
        return str(obj.loan) if obj.loan_id else None

    def validate_title(self, value):
        if not value.strip():
            raise serializers.ValidationError("A task needs a title.")
        return value

    def create(self, validated_data):
        validated_data.pop("completed", None)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        completed = validated_data.pop("completed", None)
        if completed is not None and completed != bool(instance.completed_at):
            validated_data["completed_at"] = timezone.now() if completed else None
            validated_data["completed_by"] = self.context["request"].user if completed else None
        return super().update(instance, validated_data)


class LoanAccessRequestSerializer(serializers.ModelSerializer):
    """A request for access to a loan, and the grant it became once approved (read-only view).

    can_decide: the viewer is an officer on the loan or an admin. is_mine: the viewer asked.
    """

    loan_number = serializers.CharField(source="loan.loan_number", read_only=True)
    loan_name = serializers.SerializerMethodField()
    loan_borrower = DocumentUserSerializer(source="loan.borrower", read_only=True)
    requester = DocumentUserSerializer(read_only=True)
    decided_by = DocumentUserSerializer(read_only=True)
    revoked_by = DocumentUserSerializer(read_only=True)
    can_decide = serializers.SerializerMethodField()
    is_mine = serializers.SerializerMethodField()

    class Meta:
        model = LoanAccessRequest
        fields = [
            "id", "loan", "loan_number", "loan_name", "loan_borrower", "requester", "message",
            "requested_level", "level", "status", "decided_by", "decided_at", "decision_note",
            "revoked_by", "revoked_at", "can_decide", "is_mine", "created_at", "updated_at",
        ]
        read_only_fields = fields

    def get_loan_name(self, obj):
        return str(obj.loan)

    def get_can_decide(self, obj):
        from .access_services import LoanAccessService

        return LoanAccessService.can_decide(self.context["request"].user, obj.loan)

    def get_is_mine(self, obj):
        return obj.requester_id == self.context["request"].user.pk


class LoanAccessRequestCreateSerializer(serializers.Serializer):
    loan = serializers.PrimaryKeyRelatedField(queryset=Loan.objects.filter(is_deleted=False))
    level = serializers.ChoiceField(choices=LoanAccessRequest.Level.choices, default=LoanAccessRequest.Level.READ)
    message = serializers.CharField(required=False, allow_blank=True, max_length=2000, default="")


class LoanAccessDecisionSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=["approve", "deny"])
    # Approve only; defaults to the level the requester asked for.
    level = serializers.ChoiceField(choices=LoanAccessRequest.Level.choices, required=False)
    note = serializers.CharField(required=False, allow_blank=True, max_length=2000, default="")


class LoanAccessLevelSerializer(serializers.Serializer):
    level = serializers.ChoiceField(choices=LoanAccessRequest.Level.choices)


class LoanSearchResultSerializer(serializers.Serializer):
    """A row of the staff-wide loan search: enough to recognise a loan and ask for access.

    access_level: officer (you're on it, or an admin / draw specialist in Post Closing),
    write or read (granted), or null (no access). pending_request: your open request's id.
    Expects the queryset annotated by LoanSearchView.
    """

    id = serializers.IntegerField()
    loan_number = serializers.CharField()
    name = serializers.SerializerMethodField()
    borrower_name = serializers.SerializerMethodField()
    officer_names = serializers.SerializerMethodField()
    stage_name = serializers.CharField(source="opportunity.stage.name", default=None)
    has_access = serializers.BooleanField()
    access_level = serializers.SerializerMethodField()
    pending_request = serializers.IntegerField(allow_null=True)

    def get_name(self, obj):
        return str(obj)

    def get_borrower_name(self, obj):
        return obj.borrower.get_full_name().strip() or obj.borrower.email

    def get_officer_names(self, obj):
        return [
            a.officer.get_full_name().strip() or a.officer.email
            for a in obj.officer_assignments.all() if not a.is_deleted
        ]

    def get_access_level(self, obj):
        if not obj.has_access:
            return None
        return obj.granted_level or "officer"
