# 入口：Cloud Run 域名映射（2026-10-24 起；原先是全球外部应用负载均衡器 + Cloud Armor + CDN，每月约 SGD 40，为省钱去掉）。
#   app.ailayoff.me / ailayoff.me / www → gateway；网关按域名分流，官网从存储桶取文件（见 gw/web.py site_host）。
# 证书由 Google 随域名映射自动签发。注意：映射要在 DNS 指过来之后再建（或指过来后重建）——
# 先建的话首签失败，Google 把重试排到 24 小时后（2026-10-23 因此多等了 80 分钟）。

# ---------- Cloud DNS（GoDaddy 把 NS 指到这里） ----------
# front_door = run：app / 官网的记录照域名映射给的来；否则用 legacy_records（迁移前原样搬来的旧记录）。
locals {
  front_hosts = [var.app_domain, var.site_domain, "www.${var.site_domain}"]
  # front_door = run：记录照 Cloud Run 域名映射给的来（子域名 CNAME ghs.googlehosted.com，主域名一组 A / AAAA）
  run_records = var.front_door != "run" ? {} : merge([
    for h, m in google_cloud_run_domain_mapping.front : {
      for t in distinct([for r in m.status[0].resource_records : r.type]) :
      "${h}/${t}" => { name = h, type = t, rrdatas = [for r in m.status[0].resource_records : r.rrdata if r.type == t] }
    }
  ]...)
  front_records = var.front_door == "run" ? local.run_records : merge([
    for h in local.front_hosts : { for t, v in lookup(var.legacy_records, h, {}) : "${h}/${t}" => { name = h, type = t, rrdatas = v } }
  ]...)
}

# Cloud Run 域名映射（省掉负载均衡）：三个域名都映射到网关，网关按域名分流（官网从存储桶取）。
# 证书由 Google 在 DNS 指过来之后自动签（十几分钟到一小时）。域名须先在 Search Console 验证归属（2026-10-22 已验证）。
resource "google_cloud_run_domain_mapping" "front" {
  for_each = var.front_door == "lb" ? toset([]) : toset(local.front_hosts)
  project  = var.project_id
  location = var.region
  name     = each.value
  metadata {
    namespace = var.project_id
  }
  spec {
    route_name = google_cloud_run_v2_service.gateway.name
  }
}

resource "google_dns_managed_zone" "site" {
  count    = var.manage_dns ? 1 : 0
  name     = replace(var.site_domain, ".", "-")
  project  = var.project_id
  dns_name = "${var.site_domain}."
  labels   = local.labels
  dnssec_config {
    state = "on"
  }
  lifecycle {
    precondition {
      condition     = var.front_door == "run" || alltrue([for h in local.front_hosts : contains(keys(var.legacy_records), h)])
      error_message = "front_door 不是 run 时，legacy_records 必须给出 app、官网与 www 三个域名的原记录（否则托管过来就断）。"
    }
  }
  depends_on = [google_project_service.apis]
}

resource "google_dns_record_set" "front" {
  for_each     = var.manage_dns ? local.front_records : {}
  project      = var.project_id
  managed_zone = google_dns_managed_zone.site[0].name
  name         = "${each.value.name}."
  type         = each.value.type
  ttl          = 300
  rrdatas      = each.value.rrdatas
}

resource "google_dns_record_set" "extra" {
  for_each     = var.manage_dns ? { for r in var.extra_dns_records : "${r.name}-${r.type}" => r } : {}
  project      = var.project_id
  managed_zone = google_dns_managed_zone.site[0].name
  name         = each.value.name
  type         = each.value.type
  ttl          = each.value.ttl
  rrdatas      = each.value.rrdatas
}

# ---------- 发布流水线：官网同步（只给官网存储桶的写权限，不给整个项目的存储权限） ----------
resource "google_storage_bucket_iam_member" "site_deployer" {
  bucket = google_storage_bucket.site.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${var.deployer_email}"
}
