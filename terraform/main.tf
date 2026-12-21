terraform {
  backend "gcs" {
    bucket = "nz-census-map-terraform-state"
    prefix = "terraform/state"
  }

  required_providers {
    google = {
      source = "hashicorp/google"
    }
    google-beta = {
      source = "hashicorp/google-beta"
    }
  }
}

### Local variables
locals {
  cloud_run_sa_name    = "nz-census-map-api-sa"
  frontend_domain      = "https://nz-census-map.com"
  db_server_name       = "nz-census-map-db"
  db_name              = "census_db"
  db_user              = "api_user"
  firebase_hostsite_id = "nz-census-map"
}

### Setting up providers

variable "project_id" {
  type = string
}

variable "gcp_region" {
  type = string
}

provider "google" {
  project = var.project_id
  region  = var.gcp_region
}

provider "google-beta" {
  project = var.project_id
  region  = var.gcp_region
}

### Neon DB

variable neon_connection_string {
  type = string
  sensitive = true
}

### Storage bucket
variable "bucket_name" {
  type = string
}

resource "google_storage_bucket" "api_bucket" {
  name     = var.bucket_name
  location = var.gcp_region

  cors {
    origin          = ["*"]
    method          = ["GET"]
    response_header = ["Content-Type", "Range", "Content-Range"]
    max_age_seconds = 3600
  }
}

# Open access to the bucket for all users
resource "google_storage_bucket_iam_member" "bucket_iam_member" {
  bucket = google_storage_bucket.api_bucket.name
  role   = "roles/storage.legacyObjectReader"
  member = "allUsers"
}

### Backend API

variable "cloud_run_service_name" {
  type = string
}

variable "redis_url" {
  type = string
  sensitive = true
}

resource "google_service_account" "api_sa" {
  account_id   = local.cloud_run_sa_name
  display_name = "Cloud Run SA"
}

resource "google_cloud_run_v2_service" "api" {
  name     = var.cloud_run_service_name
  location = var.gcp_region

  invoker_iam_disabled = true # Public

  template {
    service_account = google_service_account.api_sa.email

    scaling {
      min_instance_count = 0
      max_instance_count = 5
    }

    containers {
      image = "us-docker.pkg.dev/cloudrun/container/hello"
      args  = ["api"]

      resources {
        startup_cpu_boost = true
        cpu_idle          = true
      }

      env {
        name  = "NEON_CONNECTION_STRING"
        value = var.neon_connection_string
      }

      env {
        name  = "FRONTEND_DOMAIN"
        value = local.frontend_domain
      }

      env {
        name  = "REDIS_URL"
        value = var.redis_url
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].containers[0].image, # Image name
      # template[0].revistion,            # E.g. 'candidate'
      build_config,
      client, # Who deployed
      client_version,
      traffic
    ]
  }
}

### MCP server
variable "mcp_service_name" {
  type = string
}

variable "mcp_bearer_token" {
  type      = string
  sensitive = true
}

variable "qdrant_api_key" {
  type      = string
  sensitive = true
}

variable "qdrant_endpoint" {
  type      = string
  sensitive = true
}

# Same image as the API, the entrypoint picks the server via the "mcp" arg
resource "google_cloud_run_v2_service" "mcp" {
  name     = var.mcp_service_name
  location = var.gcp_region

  invoker_iam_disabled = true # Public, auth is handled by the bearer token in the app

  template {
    service_account = google_service_account.api_sa.email

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    containers {
      image = "us-docker.pkg.dev/cloudrun/container/hello"
      args  = ["mcp"]

      resources {
        startup_cpu_boost = true
        cpu_idle          = true
      }

      env {
        name  = "NEON_CONNECTION_STRING"
        value = var.neon_connection_string
      }

      env {
        name  = "MCP_BEARER_TOKEN"
        value = var.mcp_bearer_token
      }

      env {
        name  = "QDRANT_API_KEY"
        value = var.qdrant_api_key
      }

      env {
        name  = "QDRANT_ENDPOINT"
        value = var.qdrant_endpoint
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].containers[0].image,
      template[0].revision,
      build_config,
      client,
      client_version,
      traffic
    ]
  }
}

output "mcp_url" {
  value = "${google_cloud_run_v2_service.mcp.uri}/mcp"
}


### Firebase host for API
resource "google_firebase_hosting_site" "api_host_site" {
  provider = google-beta
  site_id  = local.firebase_hostsite_id
}

resource "google_firebase_hosting_version" "api_host_version" {
  provider = google-beta
  site_id  = google_firebase_hosting_site.api_host_site.site_id

  config {
    rewrites {
      glob = "**"
      run {
        service_id = google_cloud_run_v2_service.api.name
        region     = google_cloud_run_v2_service.api.location
      }
    }
  }
}

resource "google_firebase_hosting_release" "api_host_release" {
  provider     = google-beta
  site_id      = google_firebase_hosting_site.api_host_site.site_id
  version_name = google_firebase_hosting_version.api_host_version.name
}
