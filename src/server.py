#!/usr/bin/env python

import argparse
import base64
import cgi
import glob
import json
import mimetypes
import os
import random
import shutil
import ssl
import string
import threading
import time
import urllib.request
import uuid
from cgi import parse_header, parse_multipart
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, parse_qsl, urlparse

from file_writer import FileWriter
from mbtiles_writer import MbtilesWriter
from repo_writer import RepoWriter
from utils import Utils

lock = threading.Lock()
cache_lock = threading.Lock()  # Separate lock for cache operations

class serverHandler(BaseHTTPRequestHandler):
	
	# Class-level cache that persists across requests
	_directory_cache = None
	_cache_timestamp = None
	_cache_base_directory = None
		
	def randomString(self):
		return uuid.uuid4().hex.upper()[0:6]

	def writerByType(self, type):
		if(type == "mbtiles"):
			return MbtilesWriter
		elif(type == "repo"):
			return RepoWriter
		elif(type == "directory"):
			return FileWriter

	def downloadSingleTile(self, x, y, z, quad, timestamp, outputDirectory, outputFile, outputType, outputScale, source, file_cache=None):
		"""Download a single tile and return the result"""
		replaceMap = {
			"x": str(x),
			"y": str(y),
			"z": str(z),
			"quad": quad,
			"timestamp": str(timestamp),
		}

		for key, value in replaceMap.items():
			newKey = str("{" + str(key) + "}")
			outputDirectory = outputDirectory.replace(newKey, value)
			outputFile = outputFile.replace(newKey, value)

		result = {}
		filePath = os.path.join("output", outputDirectory, outputFile)
		
		# Pre-compute relative path once to avoid repeated os.path.join calls
		rel_path = os.path.join(outputDirectory, outputFile)
		
		# Use cache as optimization with disk fallback for accuracy
		file_exists = False
		if file_cache is not None:
			# First check cache (fast)
			file_exists = rel_path in file_cache
			# If not in cache, check disk as fallback (slower but accurate)
			if not file_exists:
				file_exists = self.writerByType(outputType).exists(filePath, x, y, z)
		else:
			# No cache available, check disk directly
			file_exists = self.writerByType(outputType).exists(filePath, x, y, z)

		print("\n")

		if file_exists:
			result["code"] = 200
			result["message"] = 'Tile already exists'
			print("EXISTS: " + filePath)
		else:
			tempFile = self.randomString() + ".png"
			tempFilePath = os.path.join("temp", tempFile)

			result["code"] = Utils.downloadFileScaled(source, tempFilePath, x, y, z, outputScale)
			print("HIT: " + source + "\n" + "RETURN: " + str(result["code"]))

			if os.path.isfile(tempFilePath):
				self.writerByType(outputType).addTile(lock, filePath, tempFilePath, x, y, z, outputScale)

				with open(tempFilePath, "rb") as image_file:
					result["image"] = base64.b64encode(image_file.read()).decode("utf-8")

				os.remove(tempFilePath)
				result["message"] = 'Tile Downloaded'
				print("SAVE: " + filePath)
				
				# Cache is optimization-only, no need to update it
			else:
				result["message"] = 'Download failed'

		return result

	def getDirectoryCache(self, baseDirectory, cache_ttl_seconds=300):
		"""Get or build a cache of all files in the output directory for faster existence checks"""
		current_time = time.time()
		
		# Thread-safe check and potential rebuild
		with cache_lock:
			# Check if we need to rebuild the cache
			should_rebuild = (
				serverHandler._directory_cache is None or
				serverHandler._cache_base_directory != baseDirectory or
				serverHandler._cache_timestamp is None or
				(current_time - serverHandler._cache_timestamp) > cache_ttl_seconds
			)
			
			if should_rebuild:
				print(f"Building/refreshing directory cache for {baseDirectory}...")
				start_time = time.time()
				
				# Use a more efficient approach for very large directories
				cache = set()
				file_count = 0
				try:
					if os.path.exists(baseDirectory):
						for root, dirs, files in os.walk(baseDirectory):
							# Process files in batches to avoid memory spikes
							for file in files:
								# Store relative path from base directory for consistent lookup
								rel_path = os.path.relpath(os.path.join(root, file), "output")
								cache.add(rel_path)
								file_count += 1
								
								# Log progress for very large directories
								if file_count % 50000 == 0:
									print(f"Cached {file_count} files so far...")
				except Exception as e:
					print(f"Warning: Could not build directory cache: {e}")
					return set()  # Return empty cache on error
				
				# Update class-level cache
				serverHandler._directory_cache = cache
				serverHandler._cache_timestamp = current_time
				serverHandler._cache_base_directory = baseDirectory
				
				build_time = time.time() - start_time
				print(f"Directory cache built in {build_time:.3f}s, found {len(cache)} existing files")
				
				return cache
			else:
				print(f"Using existing directory cache ({len(serverHandler._directory_cache)} files)")
				return serverHandler._directory_cache

	@classmethod
	def clearDirectoryCache(cls):
		"""Clear the persistent directory cache"""
		cls._directory_cache = None
		cls._cache_timestamp = None
		cls._cache_base_directory = None
		print("Directory cache cleared")


	def downloadTileWithMetadata(self, tile_data):
		"""Download a single tile and return result with tile metadata"""
		x, y, z, quad, timestamp, outputDirectory, outputFile, outputType, outputScale, source = tile_data
		
		result = self.downloadSingleTile(x, y, z, quad, timestamp, outputDirectory, outputFile, outputType, outputScale, source)
		result['x'] = x
		result['y'] = y
		result['z'] = z
		result['quad'] = quad
		return result

	def downloadTileWithMetadataAndCache(self, tile_data_with_cache):
		"""Download a single tile with cache and return result with tile metadata"""
		tile_data, file_cache = tile_data_with_cache
		x, y, z, quad, timestamp, outputDirectory, outputFile, outputType, outputScale, source = tile_data
		
		result = self.downloadSingleTile(x, y, z, quad, timestamp, outputDirectory, outputFile, outputType, outputScale, source, file_cache)
		result['x'] = x
		result['y'] = y
		result['z'] = z
		result['quad'] = quad
		return result

	def do_POST(self):

		ctype, pdict = cgi.parse_header(self.headers.get('Content-Type'))
		#ctype, pdict = cgi.parse_header(self.headers['content-type'])
		pdict['boundary'] = bytes(pdict['boundary'], "utf-8")
				
		content_len = int(self.headers.get('Content-length'))
		pdict['CONTENT-LENGTH'] = content_len

		postvars = cgi.parse_multipart(self.rfile, pdict)

		parts = urlparse(self.path)
		if parts.path == '/download-tile':
			x = int(postvars['x'][0])
			y = int(postvars['y'][0])
			z = int(postvars['z'][0])
			quad = str(postvars['quad'][0])
			timestamp = int(postvars['timestamp'][0])
			outputDirectory = str(postvars['outputDirectory'][0])
			outputFile = str(postvars['outputFile'][0])
			outputType = str(postvars['outputType'][0])
			outputScale = int(postvars['outputScale'][0])
			source = str(postvars['source'][0])

			result = self.downloadSingleTile(x, y, z, quad, timestamp, outputDirectory, outputFile, outputType, outputScale, source)

			self.send_response(200)
			# self.send_header("Access-Control-Allow-Origin", "*")
			self.send_header("Content-Type", "application/json")
			self.end_headers()
			self.wfile.write(json.dumps(result).encode('utf-8'))
			return

		elif parts.path == '/download-tiles':
			# Parse tiles array from JSON
			tilesJson = str(postvars['tiles'][0])
			tiles = json.loads(tilesJson)
			
			# Parse other parameters
			timestamp = int(postvars['timestamp'][0])
			outputDirectory = str(postvars['outputDirectory'][0])
			outputFile = str(postvars['outputFile'][0])
			outputType = str(postvars['outputType'][0])
			outputScale = int(postvars['outputScale'][0])
			source = str(postvars['source'][0])
			
			# Parse concurrency parameter (default to 6)
			maxWorkers = 6
			if 'maxWorkers' in postvars:
				maxWorkers = int(postvars['maxWorkers'][0])

			# Get directory cache for faster file existence checks (persistent across requests)
			baseOutputDirectory = os.path.join("output")
			file_cache = self.getDirectoryCache(baseOutputDirectory)
			cache_build_time = 0  # Will be 0 if using existing cache

			# Prepare tile data for parallel processing
			tile_tasks = []
			for tile in tiles:
				x = int(tile['x'])
				y = int(tile['y'])
				z = int(tile['z'])
				quad = str(tile['quad'])
				tile_tasks.append((x, y, z, quad, timestamp, outputDirectory, outputFile, outputType, outputScale, source))

			# Download tiles in parallel with shared cache
			results = []
			with ThreadPoolExecutor(max_workers=maxWorkers) as executor:
				# Submit all tasks with cache
				future_to_tile = {executor.submit(self.downloadTileWithMetadataAndCache, (tile_data, file_cache)): i for i, tile_data in enumerate(tile_tasks)}
				
				# Collect results as they complete
				completed_results = [None] * len(tile_tasks)
				for future in as_completed(future_to_tile):
					index = future_to_tile[future]
					try:
						result = future.result()
						completed_results[index] = result
					except Exception as exc:
						# Handle individual tile download errors
						x, y, z, quad = tile_tasks[index][:4]
						error_result = {
							'x': x, 'y': y, 'z': z, 'quad': quad,
							'code': -1, 'message': f'Download failed: {str(exc)}'
						}
						completed_results[index] = error_result
				
				results = completed_results

			# Cache is optimization-only, no updates needed

			response = {
				"results": results,
				"total": len(tiles),
				"completed": len([r for r in results if r["code"] == 200]),
				"maxWorkers": maxWorkers,
				"cacheStats": {
					"buildTime": round(cache_build_time, 3),
					"existingFiles": len(file_cache)
				}
			}

			self.send_response(200)
			# self.send_header("Access-Control-Allow-Origin", "*")
			self.send_header("Content-Type", "application/json")
			self.end_headers()
			self.wfile.write(json.dumps(response).encode('utf-8'))
			return
			
		elif parts.path == '/start-download':
			outputType = str(postvars['outputType'][0])
			outputScale = int(postvars['outputScale'][0])
			outputDirectory = str(postvars['outputDirectory'][0])
			outputFile = str(postvars['outputFile'][0])
			minZoom = int(postvars['minZoom'][0])
			maxZoom = int(postvars['maxZoom'][0])
			timestamp = int(postvars['timestamp'][0])
			bounds = str(postvars['bounds'][0])
			boundsArray = map(float, bounds.split(","))
			center = str(postvars['center'][0])
			centerArray = map(float, center.split(","))

			replaceMap = {
				"timestamp": str(timestamp),
			}

			for key, value in replaceMap.items():
				newKey = str("{" + str(key) + "}")
				outputDirectory = outputDirectory.replace(newKey, value)
				outputFile = outputFile.replace(newKey, value)

			filePath = os.path.join("output", outputDirectory, outputFile)

			self.writerByType(outputType).addMetadata(lock, os.path.join("output", outputDirectory), filePath, outputFile, "Map Tiles Downloader via AliFlux", "png", boundsArray, centerArray, minZoom, maxZoom, "mercator", 256 * outputScale)

			result = {}
			result["code"] = 200
			result["message"] = 'Metadata written'

			self.send_response(200)
			# self.send_header("Access-Control-Allow-Origin", "*")
			self.send_header("Content-Type", "application/json")
			self.end_headers()
			self.wfile.write(json.dumps(result).encode('utf-8'))
			return
			
		elif parts.path == '/end-download':
			outputType = str(postvars['outputType'][0])
			outputScale = int(postvars['outputScale'][0])
			outputDirectory = str(postvars['outputDirectory'][0])
			outputFile = str(postvars['outputFile'][0])
			minZoom = int(postvars['minZoom'][0])
			maxZoom = int(postvars['maxZoom'][0])
			timestamp = int(postvars['timestamp'][0])
			bounds = str(postvars['bounds'][0])
			boundsArray = map(float, bounds.split(","))
			center = str(postvars['center'][0])
			centerArray = map(float, center.split(","))

			replaceMap = {
				"timestamp": str(timestamp),
			}

			for key, value in replaceMap.items():
				newKey = str("{" + str(key) + "}")
				outputDirectory = outputDirectory.replace(newKey, value)
				outputFile = outputFile.replace(newKey, value)

			filePath = os.path.join("output", outputDirectory, outputFile)

			self.writerByType(outputType).close(lock, os.path.join("output", outputDirectory), filePath, minZoom, maxZoom)

			result = {}
			result["code"] = 200
			result["message"] = 'Downloaded ended'

			self.send_response(200)
			# self.send_header("Access-Control-Allow-Origin", "*")
			self.send_header("Content-Type", "application/json")
			self.end_headers()
			self.wfile.write(json.dumps(result).encode('utf-8'))
			return

	def do_GET(self):


		parts = urlparse(self.path)
		path = parts.path.strip('/')
		if path == "":
			path = "index.htm"

		file = os.path.join("./UI/", path)
		mime = mimetypes.MimeTypes().guess_type(file)[0] 

		self.send_response(200)
		# self.send_header("Access-Control-Allow-Origin", "*")
		self.send_header("Content-Type", mime)
		self.end_headers()
		
		with open(file, "rb") as f:
			self.wfile.write(f.read())
		
class serverThreadedHandler(ThreadingMixIn, HTTPServer):
	"""Handle requests in a separate thread."""

def run():
	print('Starting Server...')
	server_address = ('', 8080)
	httpd = serverThreadedHandler(server_address, serverHandler)
	print('Running Server...')

	# os.startfile('UI\\index.htm', 'open')
	print("Open http://localhost:8080/ to view the application.")

	httpd.serve_forever()
 
run()
