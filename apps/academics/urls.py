from django.urls import path, re_path
from . import views

app_name = 'academics'

urlpatterns = [
    path('students/', views.student_list, name='student_list'),
    path('students/create/', views.student_create, name='student_create'),
    path('students/merge/', views.student_merge_workbench, name='student_merge_workbench'),
    path('students/merge/search/', views.student_merge_search, name='student_merge_search'),
    path('students/duplicates/', views.student_duplicates, name='student_duplicates'),
    path('students/duplicates/review/<int:pk>/reject/', views.identity_review_reject, name='identity_review_reject'),
    re_path(r'^students/(?P<matricule>\d{4}-\d{5,}-\d)/$', views.student_by_matricule, name='student_by_matricule'),
    path('students/<int:pk>/', views.student_detail, name='student_detail'),
    path('students/<int:pk>/merge/', views.student_merge, name='student_merge'),
    path('students/<int:pk>/grades/add/', views.grade_create, name='grade_create'),
    path('students/<int:pk>/delete/', views.student_delete, name='student_delete'),
    path('students/<int:pk>/name/edit/', views.student_name_edit, name='student_name_edit'),
    path('students/<int:pk>/name/', views.student_name_display, name='student_name_display'),
    path('grades/<int:pk>/verify/', views.grade_verify, name='grade_verify'),
    path('grades/<int:pk>/edit/', views.grade_edit_inline, name='grade_edit_inline'),
    path('grades/<int:pk>/cell/', views.grade_cell, name='grade_cell'),
    path('grades/<int:pk>/delete/', views.grade_delete, name='grade_delete'),
    path('grades/<int:pk>/reassign/', views.grade_reassign, name='grade_reassign'),
    path('grades/<int:pk>/reassign/search/', views.grade_reassign_search, name='grade_reassign_search'),
    path('grades/<int:pk>/classroom/', views.grade_change_classroom, name='grade_change_classroom'),
    path('classrooms/<int:pk>/edit/', views.classroom_edit, name='classroom_edit'),
    path('resultats/', views.results_index, name='results_index'),
    path('resultats/<int:year_pk>/<int:class_pk>/', views.results_table, name='results_table'),
    path('resultats/<int:year_pk>/<int:class_pk>/verify-all/', views.results_verify_all, name='results_verify_all'),
]
