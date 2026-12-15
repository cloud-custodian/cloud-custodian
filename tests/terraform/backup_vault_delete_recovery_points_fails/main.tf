data "aws_region" "current" {}

resource "random_pet" "vault" {
  prefix = "c7n-test"
  length = 2
}

resource "aws_backup_vault" "test" {
  name          = random_pet.vault.id
  force_destroy = true
}

resource "aws_dynamodb_table" "source" {
  name         = random_pet.vault.id
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "id"

  attribute {
    name = "id"
    type = "S"
  }
}

resource "aws_iam_role" "backup" {
  name = random_pet.vault.id

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "backup.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "backup" {
  role       = aws_iam_role.backup.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSBackupServiceRolePolicyForBackup"
}

# Terraform has no resource for a recovery point, so run an on-demand backup job and wait for it.
resource "null_resource" "recovery_point" {
  depends_on = [aws_iam_role_policy_attachment.backup]

  provisioner "local-exec" {
    command = <<-CMD
      set -e
      sleep 15
      job=$(aws backup start-backup-job --region ${data.aws_region.current.name} \
        --backup-vault-name ${aws_backup_vault.test.name} \
        --resource-arn ${aws_dynamodb_table.source.arn} \
        --iam-role-arn ${aws_iam_role.backup.arn} \
        --query BackupJobId --output text)
      while true; do
        state=$(aws backup describe-backup-job --region ${data.aws_region.current.name} \
          --backup-job-id $job --query State --output text)
        case $state in
          COMPLETED) break ;;
          FAILED|ABORTED|EXPIRED) echo "backup job $job $state"; exit 1 ;;
        esac
        sleep 10
      done
    CMD
  }
}
