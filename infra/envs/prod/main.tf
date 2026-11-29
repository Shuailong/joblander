# prod 环境。先跑 ../../bootstrap 建好状态桶，再：
#   terraform init -backend-config="bucket=<状态桶>"
#   terraform apply
terraform {
  required_providers {
    google      = { source = "hashicorp/google", version = "~> 6.10" }
    google-beta = { source = "hashicorp/google-beta", version = "~> 6.10" }
    random      = { source = "hashicorp/random", version = "~> 3.6" }
  }
  backend "gcs" {
    prefix = "prod"
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

provider "google-beta" {
  project = var.project_id
  region  = var.region
}

# 只给预算用：请求里指明计费项目（预算 API 不收没有计费项目的个人登录凭据）
provider "google" {
  alias                 = "billing"
  project               = var.project_id
  region                = var.region
  user_project_override = true
  billing_project       = var.project_id
}

module "platform" {
  source = "../../modules/platform"
  providers = {
    google         = google
    google-beta    = google-beta
    google.billing = google.billing
    random         = random
  }
  project_id              = var.project_id
  region                  = var.region
  env                     = "prod"
  app_domain              = var.app_domain
  site_domain             = var.site_domain
  manage_dns              = var.manage_dns
  extra_dns_records       = var.extra_dns_records
  serve_from              = var.serve_from
  front_door              = var.front_door
  legacy_records          = var.legacy_records
  image_repo              = { project = var.shared_project_id, location = var.region, name = "joblander" }
  deployer_email          = "jl-deployer@${var.shared_project_id}.iam.gserviceaccount.com"
  engine_image            = var.engine_image
  gateway_image           = var.gateway_image
  alert_email             = var.alert_email
  alert_sms               = var.alert_sms
  iap                     = var.iap
  iap_oauth_client_secret = var.iap_oauth_client_secret
  privacy_v2_date         = var.privacy_v2_date
  gateway_settings        = var.gateway_settings
  billing_account         = var.billing_account
  monthly_budget_usd      = var.monthly_budget_usd
  budget_currency         = var.budget_currency
  # 精简版（2026-10-17 定，约 $170–230/月）：约 100 个用户的规模用不上高可用双机与引擎常驻。
  # 升档旋钮：sql.tier / high_availability、engine_min_instances / meter_min_instances（先看账单与延迟再动）
  sql = {
    tier              = "db-f1-micro" # 2026-10-22 省钱：原 db-custom-1-3840（约 SGD 87/月）→ 共享核约 SGD 13/月（无 SLA，约 25 个连接）
    high_availability = false
    disk_gb           = 20
  }
  engine_min_instances  = 0
  gateway_min_instances = 0 # 不常驻：每分钟的 /_gw/cron 让它基本一直热着，又只按请求时间计费
  meter_min_instances   = 0
  deletion_protection   = true
}
