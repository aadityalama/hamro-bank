from django.contrib import admin

from .models import Account, ChatMessage, IdempotencyRecord, Transaction


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ("account_number", "name", "balance", "created_at")
    search_fields = ("account_number", "name")


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_display = ("account", "transaction_type", "amount", "balance_after", "idempotency_record", "created_at")
    list_filter = ("transaction_type",)


@admin.register(IdempotencyRecord)
class IdempotencyRecordAdmin(admin.ModelAdmin):
    """
    View-only: these records are the proof that a request already ran.
    Editing or deleting one could let a duplicate payment through, so the
    admin can look but not add, change or delete.
    """

    list_display = ("key", "operation", "request_data", "response", "created_at")
    list_filter = ("operation",)
    search_fields = ("key",)
    readonly_fields = ("key", "operation", "request_data", "request_fingerprint", "response", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ChatMessage)
class ChatMessageAdmin(admin.ModelAdmin):
    """
    Read-only for now (chat practical, Step 2): staff can browse and search the
    chat history, but messages cannot be created, edited or deleted here.
    """

    list_display = ("sender_username", "sender", "preview", "created_at", "message_id")
    list_select_related = ("sender",)
    search_fields = ("sender_username", "content")
    list_filter = ("created_at",)
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-id")
    readonly_fields = ("message_id", "sender", "sender_username", "content", "created_at")
    fields = readonly_fields

    @admin.display(description="Message")
    def preview(self, obj):
        return obj.content if len(obj.content) <= 60 else obj.content[:57] + "..."

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
