# 网络：Cloud Run 服务经 VPC 访问内网（Cloud SQL 私有 IP），外网直接出；
# Cloud SQL 只有私有 IP；沙箱服务打上 jl-sandbox 标签，出网一律被防火墙拒绝。

resource "google_compute_network" "vpc" {
  name                    = "${local.name}-vpc"
  project                 = var.project_id
  auto_create_subnetworks = false
  depends_on              = [google_project_service.apis]
}

resource "google_compute_subnetwork" "run" {
  name                     = "${local.name}-run"
  project                  = var.project_id
  region                   = var.region
  network                  = google_compute_network.vpc.id
  ip_cidr_range            = "10.10.0.0/24"
  private_ip_google_access = true
}

# 原先有 Cloud NAT + 固定出口 IP（所有服务从一个 IP 出网）：没有任何外部服务依赖这个 IP，
# 2026-10-22 为省钱拆掉——各服务只有内网流量走 VPC，外网直接出（Cloud Run 的动态 IP）。

resource "google_compute_firewall" "sandbox_no_egress" {
  name               = "${local.name}-sandbox-deny-egress"
  project            = var.project_id
  network            = google_compute_network.vpc.id
  direction          = "EGRESS"
  priority           = 100
  target_tags        = ["jl-sandbox"]
  destination_ranges = ["0.0.0.0/0"]
  deny {
    protocol = "all"
  }
}

# Cloud SQL 私有 IP：服务网络对等
resource "google_compute_global_address" "sql_peering" {
  name          = "${local.name}-sql-peering"
  project       = var.project_id
  purpose       = "VPC_PEERING"
  address_type  = "INTERNAL"
  prefix_length = 20
  network       = google_compute_network.vpc.id
}

resource "google_service_networking_connection" "sql" {
  network                 = google_compute_network.vpc.id
  service                 = "servicenetworking.googleapis.com"
  reserved_peering_ranges = [google_compute_global_address.sql_peering.name]
}
