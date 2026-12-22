@echo off
SET BATCHPATH="%~d0%~p0"
echo --- unpack AC 'data.acd' or pack 'car' folder (data) ---
echo "%1"
%BATCHPATH%acd_file\acd_file.exe "%1"
