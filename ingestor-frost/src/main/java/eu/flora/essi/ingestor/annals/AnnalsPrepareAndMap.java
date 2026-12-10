/*
 * Ingestor
 * Copyright (C) 2026 National Research Council of Italy (CNR)/Institute of Technologies and Environmental Intelligence (ITIAm)/ESSI-Lab
 *
 * This program is free software: you can redistribute it and/or modify
 * it under the terms of the GNU Affero General Public License as published by
 * the Free Software Foundation, either version 3 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU Affero General Public License for more details.
 *
 * You should have received a copy of the GNU Affero General Public License
 * along with this program.  If not, see <https://www.gnu.org/licenses/>.
 */
package eu.flora.essi.ingestor.annals;

import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Iterator;
import java.util.List;
import java.util.stream.Stream;

import eu.flora.essi.ingestor.sta.ObservationUploadStrategy;

/**
 * Prepare raw Yearbooks data and map CSV files to STA folder structure.
 * Does not require a running FROST Server.
 */
public final class AnnalsPrepareAndMap {

    private static final String DUMMY_FROST_URL = "http://localhost:8080/FROST-Server/v1.1/";

    private AnnalsPrepareAndMap() {
    }

    public static void main(String[] args) throws Exception {
	Instant overallStart = Instant.now();

	String dataFolderStr = System.getenv("ANNALS_DATA_FOLDER");
	if (dataFolderStr == null || dataFolderStr.isEmpty()) {
	    dataFolderStr = "data";
	}
	Path rawDataFolder = Paths.get(dataFolderStr);
	Path processedDataFolder = rawDataFolder.resolve(AnnalsDataPreparer.PROCESSED_DIR);

	String localFolder = System.getenv("ANNALS_LOCAL_FOLDER");
	if (localFolder == null || localFolder.isEmpty()) {
	    localFolder = processedDataFolder.toString();
	}

	boolean doPrepare = getBooleanEnv("ANNALS_PREPARE", true);
	boolean prepareForce = getBooleanEnv("ANNALS_PREPARE_FORCE", false);
	boolean doMap = getBooleanEnv("ANNALS_MAP", true);
	boolean fast = getBooleanEnv("ANNALS_FAST", false);
	int maxObservationsPerBatch = getIntEnv("ANNALS_MAX_OBSERVATIONS_PER_BATCH",
		AnnalsToStaFolderWriter.DEFAULT_OBSERVATIONS_PER_BATCH_FILE);

	System.out.println("AnnalsPrepareAndMap configuration:");
	System.out.println("  ANNALS_DATA_FOLDER=" + rawDataFolder.toAbsolutePath());
	System.out.println("  ANNALS_PROCESSED_FOLDER=" + processedDataFolder.toAbsolutePath());
	System.out.println("  ANNALS_LOCAL_FOLDER=" + localFolder);
	System.out.println("  ANNALS_PREPARE=" + doPrepare);
	System.out.println("  ANNALS_PREPARE_FORCE=" + prepareForce);
	System.out.println("  ANNALS_MAP=" + doMap);
	System.out.println("  ANNALS_FAST=" + fast);
	System.out.println("  ANNALS_MAX_OBSERVATIONS_PER_BATCH=" + maxObservationsPerBatch);

	if (!doPrepare && !doMap) {
	    System.err.println("Nothing to do: set ANNALS_PREPARE and/or ANNALS_MAP to true");
	    System.exit(1);
	}

	if (!checkWritable(rawDataFolder, processedDataFolder)) {
	    System.exit(1);
	}

	if (doPrepare) {
	    AnnalsIngestor.prepare(rawDataFolder.toFile(), prepareForce);
	}

	if (doMap) {
	    AnnalsIngestor ingestor = new AnnalsIngestor(
		    rawDataFolder.toFile(),
		    processedDataFolder.toFile(),
		    DUMMY_FROST_URL,
		    localFolder,
		    fast,
		    false,
		    maxObservationsPerBatch,
		    ObservationUploadStrategy.DETERMINISTIC_ID,
		    false);
	    ingestor.map();
	}

	Instant overallEnd = Instant.now();
	Duration overallDuration = Duration.between(overallStart, overallEnd);
	long seconds = overallDuration.getSeconds();
	long absSeconds = Math.abs(seconds);
	String humanDuration = String.format("%d:%02d:%02d.%03d",
		absSeconds / 3600,
		(absSeconds % 3600) / 60,
		absSeconds % 60,
		overallDuration.toMillisPart());
	System.out.println("=== Yearbooks prepare/map ended at " + overallEnd + " ===");
	System.out.println("=== Yearbooks prepare/map duration: " + humanDuration + " (HH:mm:ss.SSS) ===");
    }

    private static final int MAX_REPORTED_NOT_WRITABLE = 5;

    /**
     * Checks that this process can write the processed folder and everything in it (or create it), so that a run
     * as a non-root user over files created by an earlier run as root fails early with a clear explanation instead
     * of an AccessDeniedException in the middle of preparation or mapping.
     */
    private static boolean checkWritable(Path rawDataFolder, Path processedDataFolder) throws IOException {
	Path folderToCreateIn = Files.exists(processedDataFolder) ? null : rawDataFolder;
	List<Path> notWritable = new ArrayList<>();
	long notWritableCount = 0;
	if (folderToCreateIn != null) {
	    if (Files.exists(folderToCreateIn) && !Files.isWritable(folderToCreateIn)) {
		notWritable.add(folderToCreateIn);
		notWritableCount++;
	    }
	} else {
	    try (Stream<Path> paths = Files.walk(processedDataFolder)) {
		Iterator<Path> it = paths.iterator();
		while (it.hasNext()) {
		    Path p = it.next();
		    if (!Files.isWritable(p)) {
			notWritableCount++;
			if (notWritable.size() < MAX_REPORTED_NOT_WRITABLE) {
			    notWritable.add(p);
			}
		    }
		}
	    }
	}
	if (notWritableCount == 0) {
	    return true;
	}
	System.err.println("ERROR: " + notWritableCount + " file(s)/folder(s) cannot be written by this process (user "
		+ currentUser() + "), e.g.:");
	for (Path p : notWritable) {
	    String owner;
	    try {
		owner = Files.getOwner(p).getName();
	    } catch (IOException | UnsupportedOperationException e) {
		owner = "?";
	    }
	    System.err.println("  " + p + " (owner: " + owner + ")");
	}
	System.err.println("They were probably created by an earlier run as root. Hand them over once to the user the"
		+ " container runs as (ANNALS_UID/ANNALS_GID, default 1000:1000), running on the host, in the repository folder:");
	System.err.println("  sudo chown -R \"$(id -u):$(id -g)\" data");
	return false;
    }

    /**
     * @return "uid:gid" of this process (Linux), falling back to the Java user name
     */
    private static String currentUser() {
	try {
	    String uid = null;
	    String gid = null;
	    for (String line : Files.readAllLines(Paths.get("/proc/self/status"))) {
		if (line.startsWith("Uid:")) {
		    uid = line.substring(4).trim().split("\\s+")[0];
		} else if (line.startsWith("Gid:")) {
		    gid = line.substring(4).trim().split("\\s+")[0];
		}
	    }
	    if (uid != null && gid != null) {
		return uid + ":" + gid;
	    }
	} catch (IOException | RuntimeException e) {
	    // not Linux: fall back below
	}
	return System.getProperty("user.name");
    }

    private static boolean getBooleanEnv(String name, boolean defaultValue) {
	String val = System.getenv(name);
	if (val == null || val.isEmpty()) {
	    return defaultValue;
	}
	val = val.trim().toLowerCase();
	return val.equals("true") || val.equals("1") || val.equals("yes") || val.equals("y");
    }

    private static int getIntEnv(String name, int defaultValue) {
	String val = System.getenv(name);
	if (val == null || val.isEmpty()) {
	    return defaultValue;
	}
	try {
	    return Integer.parseInt(val.trim());
	} catch (NumberFormatException e) {
	    return defaultValue;
	}
    }
}
