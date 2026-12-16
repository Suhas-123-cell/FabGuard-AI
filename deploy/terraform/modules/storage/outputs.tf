output "file_system_id" {
  value = aws_efs_file_system.this.id
}

output "file_system_arn" {
  value = aws_efs_file_system.this.arn
}

output "security_group_id" {
  value = aws_security_group.efs.id
}

output "runs_access_point_id" {
  value = aws_efs_access_point.runs.id
}

output "runs_access_point_arn" {
  value = aws_efs_access_point.runs.arn
}

output "data_access_point_id" {
  value = aws_efs_access_point.data.id
}

output "data_access_point_arn" {
  value = aws_efs_access_point.data.arn
}

output "seed_bucket_name" {
  value = aws_s3_bucket.seed.id
}

output "seed_bucket_arn" {
  value = aws_s3_bucket.seed.arn
}
