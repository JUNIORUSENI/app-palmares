from django.contrib import admin
from .models import (
    AcademicYear, ClassRoom, GradeRecord, IdentityReview,
    MatriculeRedirect, MatriculeSequence, Student, StudentAlias,
)


@admin.register(AcademicYear)
class AcademicYearAdmin(admin.ModelAdmin):
    list_display = ('label',)
    search_fields = ('label',)


@admin.register(ClassRoom)
class ClassRoomAdmin(admin.ModelAdmin):
    list_display = ('name', 'section')
    list_filter = ('section',)
    search_fields = ('name', 'section')


@admin.register(Student)
class StudentAdmin(admin.ModelAdmin):
    list_display = ('matricule', 'full_name', 'created_at')
    search_fields = ('matricule', 'full_name')
    readonly_fields = ('matricule', 'name_key', 'phonetic_key')


@admin.register(StudentAlias)
class StudentAliasAdmin(admin.ModelAdmin):
    list_display = ('full_name', 'student', 'source', 'created_at')
    list_filter = ('source',)
    search_fields = ('full_name', 'student__full_name', 'student__matricule')
    raw_id_fields = ('student',)


@admin.register(MatriculeRedirect)
class MatriculeRedirectAdmin(admin.ModelAdmin):
    list_display = ('old_matricule', 'target', 'merged_by', 'merged_at')
    search_fields = ('old_matricule', 'target__full_name', 'target__matricule')
    raw_id_fields = ('target', 'merged_by')


@admin.register(MatriculeSequence)
class MatriculeSequenceAdmin(admin.ModelAdmin):
    list_display = ('cohort_year', 'last_value')


@admin.register(IdentityReview)
class IdentityReviewAdmin(admin.ModelAdmin):
    list_display = ('student_low', 'student_high', 'score', 'status', 'created_at')
    list_filter = ('status',)
    search_fields = ('student_low__full_name', 'student_high__full_name', 'student_low__matricule', 'student_high__matricule')
    raw_id_fields = ('student_low', 'student_high', 'source_file', 'reviewed_by')


@admin.register(GradeRecord)
class GradeRecordAdmin(admin.ModelAdmin):
    list_display = ('student', 'classroom', 'academic_year', 'canonical_level', 'percentage', 'is_verified')
    list_filter = ('academic_year', 'classroom__section', 'canonical_level', 'is_verified')
    search_fields = ('student__full_name', 'student__matricule')
    raw_id_fields = ('student', 'classroom', 'academic_year', 'verified_by')
