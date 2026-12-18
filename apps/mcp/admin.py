from django.contrib import admin
from .models import Mutation, PublicationApproval


@admin.register(Mutation)
class MutationAdmin(admin.ModelAdmin):
    list_display = ("created_at", "actor", "operation", "request_id", "channel")
    list_filter = ("operation", "channel")
    readonly_fields = tuple(f.name for f in Mutation._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PublicationApproval)
class ApprovalAdmin(admin.ModelAdmin):
    list_display = ("actor", "resource", "target_status", "expires_at", "completed_at")
    readonly_fields = tuple(f.name for f in PublicationApproval._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
