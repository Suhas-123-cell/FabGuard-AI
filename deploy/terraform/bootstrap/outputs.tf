output "state_bucket" {
  value = aws_s3_bucket.state.id
}

output "backend_config" {
  description = "Paste into envs/dev/backend.hcl."
  value       = "bucket = \"${aws_s3_bucket.state.id}\"\nregion = \"${var.aws_region}\"\n"
}
