resource "random_pet" "vault" {
  prefix = "c7n-test"
  length = 2
}

resource "aws_backup_vault" "test" {
  name          = random_pet.vault.id
  force_destroy = true

  tags = {
    target-tag = "target-value"
  }
}
